"""Writing files to the platform bucket's staging prefix: one object, or an S3 multipart upload for large files."""

from __future__ import annotations

import asyncio
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from sftp_gateway.settings import SftpGatewaySettings

CONTENT_TYPE = "application/octet-stream"  # the ingest workflow sniffs the real type


class StoreUnavailableError(Exception):
    """The object store failed: the file cannot be finished."""


def s3_client(settings: SftpGatewaySettings) -> Any:
    import boto3

    return boto3.client(
        "s3",
        endpoint_url=settings.s3_endpoint,
        region_name=settings.aws_region,
        aws_access_key_id=settings.s3_access_key.get_secret_value() or None,
        aws_secret_access_key=settings.s3_secret_key.get_secret_value() or None,
    )


class Staging:
    def __init__(self, s3: Any, bucket: str) -> None:
        self.s3 = s3
        self.bucket = bucket

    async def _call(self, method: str, **kwargs: Any) -> Any:
        try:
            return await asyncio.to_thread(getattr(self.s3, method), Bucket=self.bucket, **kwargs)
        except (ClientError, BotoCoreError):
            raise StoreUnavailableError(method) from None

    async def put(self, key: str, data: bytes) -> None:
        await self._call("put_object", Key=key, Body=data, ContentType=CONTENT_TYPE)

    async def start(self, key: str) -> str:
        out = await self._call("create_multipart_upload", Key=key, ContentType=CONTENT_TYPE)
        return str(out["UploadId"])

    async def part(self, key: str, upload_id: str, number: int, data: bytes) -> str:
        out = await self._call("upload_part", Key=key, UploadId=upload_id, PartNumber=number, Body=data)
        return str(out["ETag"])

    async def complete(self, key: str, upload_id: str, etags: list[str]) -> None:
        parts = [{"ETag": etag, "PartNumber": n} for n, etag in enumerate(etags, start=1)]
        await self._call(
            "complete_multipart_upload", Key=key, UploadId=upload_id, MultipartUpload={"Parts": parts}
        )

    async def abort(self, key: str, upload_id: str) -> None:
        await self._call("abort_multipart_upload", Key=key, UploadId=upload_id)

    async def delete(self, key: str) -> None:
        await self._call("delete_object", Key=key)

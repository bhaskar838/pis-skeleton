"""Writing messages to the platform bucket's staging prefix (and, in ses mode, reading SES's copy)."""

from __future__ import annotations

import asyncio
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from mail_in.settings import MailInSettings

MESSAGE_TYPE = "message/rfc822"
_MISSING = {"404", "NoSuchKey", "NotFound"}


class StoreUnavailableError(Exception):
    """The object store failed: try the message again later."""


class MessageGoneError(Exception):
    """The message SES stored is no longer there (an earlier attempt finished and deleted it)."""


def s3_client(settings: MailInSettings) -> Any:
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
            return await asyncio.to_thread(getattr(self.s3, method), **kwargs)
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") in _MISSING:
                raise MessageGoneError(method) from None
            raise StoreUnavailableError(method) from None
        except BotoCoreError:
            raise StoreUnavailableError(method) from None

    async def put(self, key: str, data: bytes) -> None:
        await self._call("put_object", Bucket=self.bucket, Key=key, Body=data, ContentType=MESSAGE_TYPE)

    async def copy(self, key: str, source_bucket: str, source_key: str) -> None:
        await self._call(
            "copy_object",
            Bucket=self.bucket,
            Key=key,
            CopySource={"Bucket": source_bucket, "Key": source_key},
            ContentType=MESSAGE_TYPE,
            MetadataDirective="REPLACE",
        )

    async def size(self, bucket: str, key: str) -> int:
        head = await self._call("head_object", Bucket=bucket, Key=key)
        return int(head["ContentLength"])

    async def delete(self, bucket: str, key: str) -> None:
        await self._call("delete_object", Bucket=bucket, Key=key)

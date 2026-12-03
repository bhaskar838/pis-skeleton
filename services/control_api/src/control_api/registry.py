"""``registry.register_batch``: one stored Ingestion Manifest enters the tenant's raw registry (P1-T11a).

Channel-agnostic: the input is the manifest (the contract, ADR-0017) plus the schema of each stream's Bronze Parquet
files (plan D8), so files now and connectors later register the same way. It runs on the control worker (queue
``registry``), which holds the tenant DB credentials; the ingest workers never do.

1. The manifest must sit in the tenant's ``bronze/`` zone, pass the schema and name this tenant; every
   ``bronze_uri`` must point into the same zone of the platform bucket.
2. Each stream's first Parquet part gives its column names and types, and, from the writer's metadata, the table's
   display name and the header cells as received. Only the footer is read (a few ranged GETs).
3. In one transaction on the tenant DB (as ``<tenant>_rw``, behind the TenantContext guard): the batch, one
   ``raw_dataset`` per stream, then ``committed`` and a tenant-local audit event. Every step is idempotent, so an
   activity retry changes nothing; a batch ID registered with a different manifest is refused.

A refusal (invalid or misplaced manifest, missing Bronze parts) is non-retryable: retrying cannot fix the data.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import re
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any

import asyncpg
import pyarrow.parquet as pq
from temporalio import activity
from temporalio.exceptions import ApplicationError

from control_api.realtime import Publisher, org_channel
from control_api.settings import ControlSettings
from dcs_common import context
from dcs_common.ids import uuid7
from dcs_common.tenant import TenantContext
from dcs_contracts.manifest import Manifest, ManifestError, Stream, validate_manifest
from dcs_contracts.workflows import REGISTER_BATCH_ACTIVITY, RegisterBatchInput, RegisterBatchResult

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

PasswordSource = Callable[[str, str, str], Awaitable[str]]  # (org_id, tenant_id, role kind) -> password

REGISTRATION_REFUSED = "RegistrationRefused"
EVENT_TYPE = "ingestion.batch.committed"
RESERVED_PREFIX = "__dcs_"
MAX_NAME = 512
_PART = re.compile(r"^part-\d{5}\.parquet$")
_S3_URI = re.compile(r"^s3://([^/]+)/(.+)$")


class RegistrationError(Exception):
    """The manifest or its Bronze data cannot be registered as they are."""


@dataclass(frozen=True)
class BronzeShape:
    name: str
    snapshot: dict[str, Any]  # raw_dataset.schema_snapshot


class S3Seekable(io.RawIOBase):
    """A read-only, seekable view of one S3 object; every read is a ranged GET (for Parquet footers)."""

    def __init__(self, s3: S3Client, bucket: str, key: str, size: int) -> None:
        self._s3, self._bucket, self._key, self._size, self._pos = s3, bucket, key, size, 0

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self._pos

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        base = {io.SEEK_SET: 0, io.SEEK_CUR: self._pos, io.SEEK_END: self._size}[whence]
        self._pos = max(0, base + offset)
        return self._pos

    def readinto(self, buffer: Any) -> int:
        view = memoryview(buffer).cast("B")
        if self._pos >= self._size or not len(view):
            return 0
        end = min(self._pos + len(view), self._size) - 1
        body = self._s3.get_object(Bucket=self._bucket, Key=self._key, Range=f"bytes={self._pos}-{end}")[
            "Body"
        ]
        try:
            data = body.read()
        finally:
            body.close()
        view[: len(data)] = data
        self._pos += len(data)
        return len(data)


def split_s3_uri(uri: str) -> tuple[str, str]:
    match = _S3_URI.match(uri)
    if match is None:
        raise RegistrationError("not an s3:// URI")
    return match.group(1), match.group(2)


def read_bronze_shape(s3: S3Client, bucket: str, prefix: str, stream: str) -> BronzeShape:
    """Column names, types and the writer's metadata from the first Parquet part under ``prefix``."""
    listing = s3.list_objects_v2(Bucket=bucket, Prefix=prefix)
    parts = sorted(
        (o["Key"], o["Size"]) for o in listing.get("Contents", []) if _PART.match(o["Key"][len(prefix) :])
    )
    if not parts:
        raise RegistrationError("no Bronze parts under the stream's bronze_uri")
    key, size = parts[0]
    try:
        schema = pq.read_schema(io.BufferedReader(S3Seekable(s3, bucket, key, size), buffer_size=1 << 16))
    except (OSError, ValueError) as exc:  # pyarrow raises ArrowInvalid (a ValueError) for a broken footer
        raise RegistrationError(f"unreadable Bronze part ({type(exc).__name__})") from None
    meta = {k.decode(): v.decode(errors="replace") for k, v in (schema.metadata or {}).items()}
    fields = [f for f in schema if not f.name.startswith(RESERVED_PREFIX)]
    originals = _json(meta.get("dcs.original_columns"))
    if not isinstance(originals, list) or len(originals) != len(fields):
        originals = [None] * len(fields)
    columns = [
        {"name": f.name, "original": o if isinstance(o, str) else None, "type": str(f.type)}
        for f, o in zip(fields, originals, strict=True)
    ]
    snapshot = {
        "bronze_version": meta.get("dcs.bronze_version"),
        "parser": meta.get("dcs.parser"),
        "columns": columns,
    }
    return BronzeShape((meta.get("dcs.table") or stream)[:MAX_NAME], snapshot)


def _json(text: str | None) -> Any:
    try:
        return None if text is None else json.loads(text)
    except ValueError:
        return None


def _refused(message: str) -> ApplicationError:
    return ApplicationError(message, type=REGISTRATION_REFUSED, non_retryable=True)


@dataclass
class RegistryActivities:
    settings: ControlSettings
    s3: S3Client
    passwords: PasswordSource
    publisher: Publisher | None = None

    def all(self) -> list[Any]:
        return [self.register_batch]

    @activity.defn(name=REGISTER_BATCH_ACTIVITY)
    async def register_batch(self, inp: RegisterBatchInput) -> RegisterBatchResult:
        ctx = TenantContext(uuid.UUID(inp.org_id), inp.tenant_id)
        context.tenant_id_var.set(ctx.tenant_id)
        try:
            raw, doc, shapes = await self._read(ctx, inp.manifest_key)
        except RegistrationError as exc:
            raise _refused(str(exc)) from exc
        password = await self.passwords(inp.org_id, ctx.tenant_id, "rw")
        conn = await asyncpg.connect(
            host=self.settings.tenant_db_host,
            port=self.settings.tenant_db_port,
            user=ctx.role("rw"),
            password=password,
            database=ctx.db_name,
        )
        try:
            ctx.assert_database(await conn.fetchval("SELECT current_database()"))
            async with conn.transaction():
                committed = await self._write(conn, inp.manifest_key, raw, doc, shapes)
        except RegistrationError as exc:
            raise _refused(str(exc)) from exc
        finally:
            await conn.close()
        if committed and self.publisher is not None:
            await self.publisher.publish(
                org_channel(ctx.tenant_id),
                {
                    "type": EVENT_TYPE,
                    "batch_id": doc["batch_id"],
                    "source_id": doc["source_id"],
                    "channel": doc["channel"],
                    "datasets": len(doc["streams"]),
                },
            )
        return RegisterBatchResult(doc["batch_id"], len(doc["streams"]), committed)

    async def _read(self, ctx: TenantContext, key: str) -> tuple[bytes, Manifest, list[BronzeShape]]:
        zone, bucket = ctx.object_prefix("bronze"), self.settings.s3_bucket
        if not key.startswith(zone) or ".." in key.split("/"):
            raise RegistrationError("the manifest is outside the tenant's Bronze zone")
        raw = await asyncio.to_thread(self._get, bucket, key)
        try:
            loaded = json.loads(raw)
        except ValueError:
            raise RegistrationError("the manifest is not JSON") from None
        try:
            doc = validate_manifest(loaded)
        except ManifestError as exc:  # the message names JSON paths and rules only
            raise RegistrationError(str(exc)) from None
        if doc["tenant_id"] != ctx.tenant_id:
            raise RegistrationError("the manifest names another tenant")
        if len({s["stream"] for s in doc["streams"]}) != len(doc["streams"]):
            raise RegistrationError("the manifest lists a stream twice")
        shapes = []
        for stream in doc["streams"]:
            uri_bucket, prefix = split_s3_uri(stream["bronze_uri"])
            if uri_bucket != bucket or not prefix.startswith(zone) or ".." in prefix.split("/"):
                raise RegistrationError("a bronze_uri points outside the tenant's Bronze zone")
            shapes.append(
                await asyncio.to_thread(read_bronze_shape, self.s3, bucket, prefix, stream["stream"])
            )
        return raw, doc, shapes

    def _get(self, bucket: str, key: str) -> bytes:
        body = self.s3.get_object(Bucket=bucket, Key=key)["Body"]
        try:
            data: bytes = body.read()
        finally:
            body.close()
        return data

    async def _write(
        self, conn: asyncpg.Connection, key: str, raw: bytes, doc: Manifest, shapes: list[BronzeShape]
    ) -> bool:
        batch = uuid.UUID(doc["batch_id"])
        uri = f"s3://{self.settings.s3_bucket}/{key}"
        checksum = "sha256:" + hashlib.sha256(raw).hexdigest()
        inserted = await conn.fetchval(
            "INSERT INTO raw_registry.ingestion_batch (id, source_id, channel, manifest_version, manifest, "
            "manifest_uri, checksums, extracted_at) VALUES ($1, $2, $3, $4, $5::jsonb, $6, $7::jsonb, $8) "
            "ON CONFLICT (id) DO NOTHING RETURNING id",
            batch,
            doc["source_id"],
            doc["channel"],
            doc["manifest_version"],
            json.dumps(doc, ensure_ascii=False),
            uri,
            json.dumps({"manifest": checksum}),
            datetime.fromisoformat(doc["extracted_at"]),
        )
        if inserted is None:
            stored = await conn.fetchrow(
                "SELECT manifest_uri, checksums ->> 'manifest' AS checksum FROM raw_registry.ingestion_batch "
                "WHERE id = $1",
                batch,
            )
            if stored is None or (stored["manifest_uri"], stored["checksum"]) != (uri, checksum):
                raise RegistrationError("this batch ID is already registered with another manifest")
        for stream, shape in zip(doc["streams"], shapes, strict=True):
            await self._dataset(conn, batch, doc["source_id"], stream, shape)
        committed = await conn.fetchval(
            "UPDATE raw_registry.ingestion_batch SET status = 'committed', committed_at = now() "
            "WHERE id = $1 AND status = 'registered' RETURNING id",
            batch,
        )
        if committed is None:
            return False
        details = {
            "source_id": doc["source_id"],
            "channel": doc["channel"],
            "datasets": len(doc["streams"]),
            "rows": sum(s["row_count"] for s in doc["streams"]),
        }
        await conn.execute(
            "INSERT INTO audit_local.event (actor_type, actor_id, action, target_type, target_id, details) "
            "VALUES ('system', 'control-worker', $1, 'ingestion_batch', $2, $3::jsonb)",
            EVENT_TYPE,
            str(batch),
            json.dumps(details),
        )
        return True

    @staticmethod
    async def _dataset(
        conn: asyncpg.Connection, batch: uuid.UUID, source_id: str, stream: Stream, shape: BronzeShape
    ) -> None:
        await conn.execute(
            "INSERT INTO raw_registry.raw_dataset (id, batch_id, source_id, stream, name, source_locator, "
            "bronze_uri, schema_snapshot, schema_hash, row_count) "
            "VALUES ($1, $2, $3, $4, $5, $6::jsonb, $7, $8::jsonb, $9, $10) ON CONFLICT (batch_id, stream) DO NOTHING",
            uuid7(),
            batch,
            source_id,
            stream["stream"],
            shape.name,
            json.dumps(stream.get("source_locator", {}), ensure_ascii=False),
            stream["bronze_uri"],
            json.dumps(shape.snapshot, ensure_ascii=False),
            stream["schema_snapshot_hash"],
            stream["row_count"],
        )

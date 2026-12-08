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

``registry.profile_batch`` (P1-T11b, ADR-0021; full since P2-T1a, ADR-0052) then gives each dataset of a committed
batch its profile (``control_api.profiling``): one ``dataset_profile`` row, one ``column_profile`` row per column,
status ``profiled``, and its column signatures and inclusion dependencies with the tenant's other datasets
(``control_api.inclusion``, ADR-0054), in one transaction per dataset, and announces ``dataset.profiled``. A
dataset that cannot be profiled keeps status ``registered`` and the others go on.

``registry.index_documents`` (P1-T7e, ADR-0029) puts the text of each document in a committed batch (the ``text``
dataset the documents parser wrote) into the tenant's searchable documents store (``control_api.documents``): one
``documents.document`` row and its chunks in one transaction per document, and announces ``documents.indexed``. A
document whose text cannot be read is left out and the others go on.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any

import asyncpg
import pyarrow.parquet as pq
from temporalio import activity
from temporalio.exceptions import ApplicationError

from control_api import inclusion
from control_api.config.catalog import SETTINGS_BY_KEY
from control_api.documents import (
    DOCUMENT_PARSERS,
    INDEXER_VERSION,
    TEXT_CONTENT,
    Chunker,
    TextColumns,
    TextDatasetError,
    text_batches,
)
from control_api.profiling import (
    PROFILER_VERSION,
    RESERVED_PREFIX,
    DatasetProfile,
    ProfileError,
    profile_dataset,
)
from control_api.realtime import Publisher, org_channel
from control_api.settings import ControlSettings
from dcs_common import context
from dcs_common.ids import uuid7
from dcs_common.objects import ZoneError, list_objects, open_ranged, zone_prefix
from dcs_common.tenant import TenantContext
from dcs_contracts.manifest import Manifest, ManifestError, Stream, validate_manifest
from dcs_contracts.workflows import (
    INDEX_DOCUMENTS_ACTIVITY,
    PROFILE_BATCH_ACTIVITY,
    REGISTER_BATCH_ACTIVITY,
    IndexDocumentsInput,
    IndexDocumentsResult,
    ProfileBatchInput,
    ProfileBatchResult,
    RegisterBatchInput,
    RegisterBatchResult,
)

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

    from control_api.config import ConfigRegistry

log = logging.getLogger(__name__)

PasswordSource = Callable[[str, str, str], Awaitable[str]]  # (org_id, tenant_id, role kind) -> password

REGISTRATION_REFUSED = "RegistrationRefused"
EVENT_TYPE = "ingestion.batch.committed"
PROFILED_EVENT = "dataset.profiled"
INDEXED_EVENT = "documents.indexed"
FULL_SCAN_SETTING = "wheels.profile_full_scan_rows"
INDEX_CHARS_SETTING = "wheels.documents_index_max_chars"
CHUNK_COLUMNS = ["document_id", "ordinal", "block", "part", "page", "kind", "level", "text", "locator"]
MAX_NAME = 512
_PART = re.compile(r"^part-\d{5}\.parquet$")


class RegistrationError(Exception):
    """The manifest or its Bronze data cannot be registered as they are."""


@dataclass(frozen=True)
class BronzeShape:
    name: str
    snapshot: dict[str, Any]  # raw_dataset.schema_snapshot


def bronze_parts(s3: S3Client, bucket: str, prefix: str) -> list[tuple[str, int]]:
    """The Parquet parts of one Bronze dataset, in order (``part-00000.parquet`` …)."""
    return [(k, n) for k, n in list_objects(s3, bucket, prefix) if _PART.match(k[len(prefix) :])]


def read_bronze_shape(s3: S3Client, bucket: str, prefix: str, stream: str) -> BronzeShape:
    """Column names, types and the writer's metadata from the first Parquet part under ``prefix``."""
    parts = bronze_parts(s3, bucket, prefix)
    if not parts:
        raise RegistrationError("no Bronze parts under the stream's bronze_uri")
    key, size = parts[0]
    try:
        schema = pq.read_schema(open_ranged(s3, bucket, key, size, buffer=1 << 16))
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
    config: ConfigRegistry | None = None  # panel settings; None: catalog defaults (tests)

    def all(self) -> list[Any]:
        return [self.register_batch, self.profile_batch, self.index_documents]

    @asynccontextmanager
    async def tenant_db(self, ctx: TenantContext) -> AsyncIterator[asyncpg.Connection]:
        """A connection to the tenant DB as ``<tenant>_rw``, after the TenantContext guard."""
        password = await self.passwords(str(ctx.org_id), ctx.tenant_id, "rw")
        conn = await asyncpg.connect(
            host=self.settings.tenant_db_host,
            port=self.settings.tenant_db_port,
            user=ctx.role("rw"),
            password=password,
            database=ctx.db_name,
        )
        try:
            ctx.assert_database(await conn.fetchval("SELECT current_database()"))
            yield conn
        finally:
            await conn.close()

    @activity.defn(name=REGISTER_BATCH_ACTIVITY)
    async def register_batch(self, inp: RegisterBatchInput) -> RegisterBatchResult:
        ctx = TenantContext(uuid.UUID(inp.org_id), inp.tenant_id)
        context.tenant_id_var.set(ctx.tenant_id)
        try:
            raw, doc, shapes = await self._read(ctx, inp.manifest_key)
        except RegistrationError as exc:
            raise _refused(str(exc)) from exc
        try:
            async with self.tenant_db(ctx) as conn, conn.transaction():
                committed = await self._write(conn, inp.manifest_key, raw, doc, shapes)
        except RegistrationError as exc:
            raise _refused(str(exc)) from exc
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
            try:
                prefix = zone_prefix(ctx, stream["bronze_uri"], bucket, "bronze")
            except ZoneError:
                raise RegistrationError("a bronze_uri points outside the tenant's Bronze zone") from None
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

    # ------------------------------------------------------------------------------------------ profiles
    @activity.defn(name=PROFILE_BATCH_ACTIVITY)
    async def profile_batch(self, inp: ProfileBatchInput) -> ProfileBatchResult:
        ctx = TenantContext(uuid.UUID(inp.org_id), inp.tenant_id)
        context.tenant_id_var.set(ctx.tenant_id)
        try:
            batch = uuid.UUID(inp.batch_id)
        except ValueError:
            raise _refused("the batch ID is not a UUID") from None
        limit = await self._full_scan_rows()
        async with self.tenant_db(ctx) as conn:
            datasets = await conn.fetch(
                "SELECT d.id, d.bronze_uri, d.row_count, d.schema_snapshot FROM raw_registry.raw_dataset d "
                "JOIN raw_registry.ingestion_batch b ON b.id = d.batch_id "
                "WHERE d.batch_id = $1 AND d.status = 'registered' AND b.status = 'committed' ORDER BY d.stream",
                batch,
            )
        profiled = sampled = 0
        for row in datasets:
            if activity.in_activity():
                activity.heartbeat()
            try:
                profile = await self._profile(ctx, row, limit)
            except ProfileError as exc:  # the message names rules and exception types only
                log.warning("dataset not profiled", extra={"dataset_id": str(row["id"]), "reason": str(exc)})
                continue
            async with self.tenant_db(ctx) as conn, conn.transaction():
                wrote = await self._write_profile(conn, row["id"], profile)
            if not wrote:
                continue  # an earlier attempt profiled it
            profiled += 1
            sampled += profile.sampled
            if self.publisher is not None:
                await self.publisher.publish(
                    org_channel(ctx.tenant_id),
                    {
                        "type": PROFILED_EVENT,
                        "batch_id": str(batch),
                        "dataset_id": str(row["id"]),
                        "sampled": profile.sampled,
                    },
                )
        # Every dataset of the batch with a profile, whichever attempt wrote it: an earlier attempt's datasets are no
        # longer 'registered', so the query above does not return them on a retry.
        async with self.tenant_db(ctx) as conn:
            with_profile = await conn.fetch(
                "SELECT d.id FROM raw_registry.raw_dataset d "
                "JOIN raw_registry.dataset_profile p ON p.dataset_id = d.id WHERE d.batch_id = $1 ORDER BY d.stream",
                batch,
            )
        return ProfileBatchResult(str(batch), profiled, sampled, [str(r["id"]) for r in with_profile])

    async def _full_scan_rows(self) -> int:
        return await self._setting(FULL_SCAN_SETTING)

    async def _profile(self, ctx: TenantContext, row: asyncpg.Record, limit: int) -> DatasetProfile:
        bucket = self.settings.s3_bucket
        try:
            prefix = zone_prefix(ctx, row["bronze_uri"], bucket, "bronze")
        except ZoneError:
            raise ProfileError("the dataset's bronze_uri is outside the tenant's Bronze zone") from None
        snapshot = row["schema_snapshot"]
        snapshot = _json(snapshot) if isinstance(snapshot, str) else snapshot
        columns = snapshot.get("columns") if isinstance(snapshot, dict) else None
        originals = {
            c["name"]: c.get("original") if isinstance(c.get("original"), str) else None
            for c in columns or []
            if isinstance(c, dict) and isinstance(c.get("name"), str)
        }
        parts = await asyncio.to_thread(bronze_parts, self.s3, bucket, prefix)
        return await asyncio.to_thread(
            profile_dataset,
            self.s3,
            bucket,
            parts,
            row_count=row["row_count"],
            originals=originals,
            limit_rows=limit,
            threads=self.settings.profile_threads,
            memory_mb=self.settings.profile_memory_mb,
            temp_dir=self.settings.profile_temp_dir or None,
        )

    @staticmethod
    async def _write_profile(
        conn: asyncpg.Connection, dataset_id: uuid.UUID, profile: DatasetProfile
    ) -> bool:
        inserted = await conn.fetchval(
            "INSERT INTO raw_registry.dataset_profile (dataset_id, row_count, column_count, profiler_version, "
            "profile) VALUES ($1, $2, $3, $4, $5::jsonb) ON CONFLICT (dataset_id) DO NOTHING RETURNING dataset_id",
            dataset_id,
            profile.row_count,
            len(profile.columns),
            PROFILER_VERSION,
            json.dumps(profile.document()),
        )
        if inserted is None:
            return False
        await conn.executemany(
            "INSERT INTO raw_registry.column_profile (dataset_id, ordinal, name, original_name, inferred_type, "
            "null_count, distinct_count, stats) VALUES ($1, $2, $3, $4, $5, $6, $7, $8::jsonb)",
            [
                (
                    dataset_id,
                    c.ordinal,
                    c.name,
                    c.original_name,
                    c.inferred_type,
                    c.null_count,
                    c.distinct_count,
                    json.dumps(c.stats, ensure_ascii=False),
                )
                for c in profile.columns
            ],
        )
        await conn.execute(
            "UPDATE raw_registry.raw_dataset SET status = 'profiled' WHERE id = $1 AND status = 'registered'",
            dataset_id,
        )
        # Inclusion dependencies with the tenant's other datasets (ADR-0054), in the same transaction.
        await inclusion.store(conn, dataset_id, profile.signatures)
        await inclusion.link(conn, dataset_id, profile.signatures)
        return True

    # ----------------------------------------------------------------------------------------- documents
    @activity.defn(name=INDEX_DOCUMENTS_ACTIVITY)
    async def index_documents(self, inp: IndexDocumentsInput) -> IndexDocumentsResult:
        ctx = TenantContext(uuid.UUID(inp.org_id), inp.tenant_id)
        context.tenant_id_var.set(ctx.tenant_id)
        try:
            batch = uuid.UUID(inp.batch_id)
        except ValueError:
            raise _refused("the batch ID is not a UUID") from None
        max_chars = await self._setting(INDEX_CHARS_SETTING)
        async with self.tenant_db(ctx) as conn:
            texts = await conn.fetch(
                "SELECT d.id, d.batch_id, d.source_id, d.bronze_uri, d.source_locator, d.schema_snapshot "
                "FROM raw_registry.raw_dataset d JOIN raw_registry.ingestion_batch b ON b.id = d.batch_id "
                "WHERE d.batch_id = $1 AND b.status = 'committed' AND d.source_locator ->> 'content' = $2 "
                "AND split_part(d.schema_snapshot ->> 'parser', '/', 1) = ANY($3::text[]) "
                "AND NOT EXISTS (SELECT 1 FROM documents.document x WHERE x.dataset_id = d.id) ORDER BY d.stream",
                batch,
                TEXT_CONTENT,
                DOCUMENT_PARSERS,
            )
        documents = chunks = 0
        for row in texts:
            if activity.in_activity():
                activity.heartbeat()
            try:
                indexed = await self._index(ctx, row, max_chars)
            except (
                TextDatasetError,
                OSError,
                ValueError,
            ) as exc:  # pyarrow's errors are OSError / ValueError
                log.warning(
                    "document not indexed", extra={"dataset_id": str(row["id"]), "reason": type(exc).__name__}
                )
                continue
            if indexed is None:
                continue  # an earlier attempt indexed it
            document_id, count = indexed
            documents += 1
            chunks += count
            if self.publisher is not None:
                await self.publisher.publish(
                    org_channel(ctx.tenant_id),
                    {
                        "type": INDEXED_EVENT,
                        "batch_id": str(batch),
                        "document_id": str(document_id),
                        "dataset_id": str(row["id"]),
                        "chunks": count,
                    },
                )
        return IndexDocumentsResult(str(batch), documents, chunks)

    async def _setting(self, key: str) -> int:
        if self.config is not None:
            return await self.config.get_int(key)
        default: int = SETTINGS_BY_KEY[key].default
        return default

    async def _index(
        self, ctx: TenantContext, row: asyncpg.Record, max_chars: int
    ) -> tuple[uuid.UUID, int] | None:
        """One document and its chunks, in one transaction; None when the document is indexed already."""
        bucket = self.settings.s3_bucket
        try:
            prefix = zone_prefix(ctx, row["bronze_uri"], bucket, "bronze")
        except ZoneError:
            raise TextDatasetError("the dataset's bronze_uri is outside the tenant's Bronze zone") from None
        snapshot = row["schema_snapshot"]
        snapshot = _json(snapshot) if isinstance(snapshot, str) else snapshot
        columns = TextColumns.of(snapshot if isinstance(snapshot, dict) else {})
        locator = row["source_locator"]
        locator = (_json(locator) if isinstance(locator, str) else locator) or {}
        parts = await asyncio.to_thread(bronze_parts, self.s3, bucket, prefix)
        chunker = Chunker(columns, max_chars)
        batches = text_batches(self.s3, bucket, parts, columns)
        document_id = uuid7()
        try:
            async with self.tenant_db(ctx) as conn, conn.transaction():
                inserted = await conn.fetchval(
                    "INSERT INTO documents.document (id, dataset_id, batch_id, source_id, file, archive_member, "
                    "unit, indexer_version) VALUES ($1, $2, $3, $4, $5, $6, $7, $8) "
                    "ON CONFLICT (dataset_id) DO NOTHING RETURNING id",
                    document_id,
                    row["id"],
                    row["batch_id"],
                    row["source_id"],
                    _text(locator.get("file")),
                    _text(locator.get("archive_member")),
                    columns.unit,
                    INDEXER_VERSION,
                )
                if inserted is None:
                    return None
                while not chunker.truncated:
                    rows = await asyncio.to_thread(next, batches, None)
                    if rows is None:
                        break
                    records = chunker.add(rows)
                    if records:
                        await conn.copy_records_to_table(
                            "chunk",
                            schema_name="documents",
                            columns=CHUNK_COLUMNS,
                            records=[(document_id, *r) for r in records],
                        )
                    if activity.in_activity():
                        activity.heartbeat()
                await conn.execute(
                    "UPDATE documents.document SET title = $2, page_count = $3, block_count = $4, chunk_count = $5, "
                    "char_count = $6, truncated = $7 WHERE id = $1",
                    document_id,
                    chunker.name,
                    chunker.pages,
                    chunker.blocks,
                    chunker.chunks,
                    chunker.chars,
                    chunker.truncated,
                )
        finally:
            await asyncio.to_thread(batches.close)
        return document_id, chunker.chunks


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None

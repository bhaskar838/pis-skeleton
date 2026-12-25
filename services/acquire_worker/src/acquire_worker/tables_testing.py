"""An office's part of a database sync (P5-T5b2, ADR-0178), for tests: ``Office`` answers DCS's jobs from a SQLite shop
(``dcs_connector_sdk.sql.testing``) by the rules the Bridge Agent keeps (``bridge_agent/internal/database``), and
``Relay`` writes such an answer where the Bridge Relay does."""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pyarrow as pa
from sqlalchemy import inspect

from acquire_worker.tables import KINDS, heard, said
from acquire_worker.testing import Pieces
from dcs_connector_sdk.sql.connector import SqlTable
from dcs_connector_sdk.sql.reading import PageSize
from dcs_connector_sdk.sql.testing import Lite, nearby
from dcs_connector_sdk.sql.values import decode
from dcs_connector_sdk.types import ResolvedConfig, StreamSelection
from dcs_contracts.bridge.v1 import bridge_pb2 as pb
from dcs_contracts.workflows import bridge_chunk_key

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

CURSORS = {kind: number for number, kind in KINDS.items()}


def ended(outcome: pb.JobOutcome, reason: pb.JobReason = pb.JOB_REASON_UNSPECIFIED) -> pb.JobFinished:
    return pb.JobFinished(outcome=outcome, reason=reason)


def add_part(finished: pb.JobFinished, pieces: Pieces, document: bytes, **content: Any) -> None:
    """One more part of an answer, its document cut into two pieces, the first compressed."""
    middle = (len(document) + 1) // 2
    cuts = [document[:middle], document[middle:]] if len(document) > 1 else [document]
    finished.parts.append(
        pb.Part(
            first_chunk=len(pieces),
            chunk_count=len(cuts),
            size_bytes=len(document),
            sha256=hashlib.sha256(document).digest(),
            **content,
        )
    )
    for n, cut in enumerate(cuts):
        pieces.append((cut, "none") if n else (pa.compress(cut, "zstd", asbytes=True), "zstd"))
    finished.chunk_count = len(pieces)


@dataclass
class Office:
    """A computer beside the shop at ``path``. ``patience``: parts it sends before its own time is over (0: no end)."""

    path: Path
    patience: int = 0
    asked: list[pb.Job] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.shop = Lite(nearby)
        self.cfg = ResolvedConfig({"path": str(self.path)}, "api_key", {"key": "k" * 12})

    def answer(self, job: pb.Job) -> tuple[pb.JobFinished, Pieces]:
        self.asked.append(job)
        if job.HasField("discover_tables"):
            finished, pieces = ended(pb.JOB_OUTCOME_SUCCEEDED), Pieces()
            add_part(finished, pieces, self.catalog().SerializeToString(), catalog=pb.CatalogPart())
            return finished, pieces
        return self._read(job.read_table)

    def catalog(self) -> pb.TableCatalog:
        catalog = pb.TableCatalog()
        with self.shop.session(self.cfg) as conn:
            inspector = inspect(conn)
            for t in self.shop.tables(self.cfg).tables:
                name = str(t.table)
                first = {i["column_names"][0] for i in inspector.get_indexes(name)}
                found = catalog.tables.add(is_view=t.kind == "view", primary_key=t.primary_key)
                found.table.name = name
                for c in t.columns:
                    column = found.columns.add(
                        name=c.name, declared_type=c.declared, nullable=c.nullable, indexed=c.name in first
                    )
                    if c.cursor is not None:
                        column.cursor = CURSORS[c.cursor]  # type: ignore[assignment]
                for f in t.foreign_keys:
                    found.foreign_keys.add(
                        columns=f.columns,
                        referred_table=pb.TableRef(name=f.referred_table),
                        referred_columns=f.referred_columns,
                    )
        return catalog

    def _read(self, asked: pb.ReadTable) -> tuple[pb.JobFinished, Pieces]:
        held = {t.table: t.name for t in self.shop.tables(self.cfg).tables}
        if asked.table.name not in held:
            return ended(pb.JOB_OUTCOME_FAILED, pb.JOB_REASON_TABLE_NOT_FOUND), Pieces()
        chosen = StreamSelection(held[asked.table.name], cursor=asked.cursor or None, key=tuple(asked.key))
        with self.shop.opened(self.cfg, chosen) as table:
            if not asked.key:
                return self._whole(asked, table)
            return self._pages(asked, table)

    def _send(
        self,
        asked: pb.ReadTable,
        table: SqlTable,
        rows: Sequence[Any],
        finished: pb.JobFinished,
        pieces: Pieces,
    ) -> None:
        self.shop.limits = type(self.shop.limits)(max_value_bytes=asked.limits.max_value_bytes)
        counts: dict[str, int] = {}
        records = table.records(rows, counts)
        lines = "".join(json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n" for r in records)
        add_part(finished, pieces, lines.encode(), rows=pb.RowsPart(rows=len(records)))
        finished.table_read.rows += len(records)
        finished.table_read.values_too_large += counts.get("value_too_large", 0)

    def _whole(self, asked: pb.ReadTable, table: SqlTable) -> tuple[pb.JobFinished, Pieces]:
        finished, pieces = ended(pb.JOB_OUTCOME_SUCCEEDED), Pieces()
        finished.table_read.SetInParent()
        for rows in table.whole(asked.limits.max_rows):
            if finished.table_read.rows + len(rows) > asked.limits.max_rows:
                return ended(pb.JOB_OUTCOME_FAILED, pb.JOB_REASON_TABLE_TOO_LARGE), Pieces()
            self._send(asked, table, rows, finished, pieces)
        finished.table_read.complete = True
        return finished, pieces

    def _pages(self, asked: pb.ReadTable, table: SqlTable) -> tuple[pb.JobFinished, Pieces]:
        finished, pieces = ended(pb.JOB_OUTCOME_SUCCEEDED), Pieces()
        read = finished.table_read
        read.SetInParent()
        position = tuple(heard(v) for v in asked.position) or None
        size = PageSize(asked.limits.page_rows)
        if asked.HasField("since"):
            kind = None if table.cursor is None else table.cursor.type
            chunks = table.increment(decode(heard(asked.since), kind), position, size)
        else:
            if position is None and table.not_a_key():
                return ended(pb.JOB_OUTCOME_FAILED, pb.JOB_REASON_KEY_NOT_UNIQUE), Pieces()
            if position is None and table.cursor is not None:
                read.high_water.CopyFrom(said(table.high_water()))
            chunks = table.snapshot(position, size)
        for sent, chunk in enumerate(chunks, start=1):
            self._send(asked, table, chunk.rows, finished, pieces)
            size.read(len(chunk.rows), 1)
            if not chunk.last and (read.rows >= asked.limits.max_rows or sent == self.patience):
                read.position.extend(said(v) for v in chunk.position)
                return finished, pieces
        read.complete = True
        return finished, pieces


@dataclass
class Relay:
    """The relay's hand on one organisation's jobs: its login, and staging."""

    db: Any  # the relay's login, an asyncpg connection: this package never names a tenant database's driver (P4 D3)
    s3: S3Client
    bucket: str
    staging: str  # the prefix
    org_id: str
    tenant_id: str

    async def run(self, sql: str, *args: Any) -> None:
        async with self.db.transaction():
            await self.db.execute("SELECT set_config('app.org_id', $1, true)", self.org_id)
            await self.db.execute(sql, *args)

    def key(self, job_id: str, attempt: int, index: int) -> str:
        return bridge_chunk_key(self.staging, self.tenant_id, job_id, attempt, index)

    async def answer(self, job_id: str, finished: pb.JobFinished, pieces: Pieces, attempt: int = 1) -> None:
        """What the relay does with a machine's answer."""
        job = uuid.UUID(job_id)
        for index, (data, compression) in enumerate(pieces):
            self.s3.put_object(Bucket=self.bucket, Key=self.key(job_id, attempt, index), Body=data)
            await self.run(
                "INSERT INTO bridge_chunk (job_id, attempt, index, org_id, size, sha256, compression) "
                "VALUES ($1, $2, $3, $4, $5, $6, $7)",
                job,
                attempt,
                index,
                uuid.UUID(self.org_id),
                len(data),
                hashlib.sha256(data).digest(),
                compression,
            )
        outcome = pb.JobOutcome.Name(finished.outcome).removeprefix("JOB_OUTCOME_").lower()
        reason = pb.JobReason.Name(finished.reason).removeprefix("JOB_REASON_").lower()
        await self.run(
            "UPDATE bridge_job SET status = 'finished', attempt = $2, next_index = $3, received = $4, "
            "finished_at = now(), outcome = $5, reason = $6, result = $7 WHERE id = $1",
            job,
            attempt,
            len(pieces),
            sum(len(d) for d, _ in pieces),
            outcome,
            reason if finished.reason else None,
            finished.SerializeToString(),
        )

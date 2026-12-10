"""Load one dataset into the tenant's core with an accepted Mapping Spec (P2-T9b1, plan D9, ADR-0046).

``prepare`` reads the spec, the dataset and its batch from the tenant DB, and the committed datasets its lookups
read (ADR-0065), and compiles the spec (``dcs_transform.compiler``). The caller then copies the Bronze parts of the
dataset and of each lookup's dataset into a work directory, and ``load`` stages them with DuckDB and writes ``core``
in one transaction, as the tenant's worker role (``<tenant>_rw``):

1. Each entity's stage rows are copied (binary ``COPY``) into a temporary table, in batches.
2. Rows with reasons go to ``core_quarantine.<entity>``. The dataset's earlier, unreleased quarantine rows are
   replaced, so the quarantine always shows the latest load.
3. Dimensions are written as versions (SCD-2). A version's ``valid_from`` is the batch's ``extracted_at``, so loading
   the same Bronze again writes the same rows. A row whose current version is older and different is closed
   (``valid_to``) and a new version is added. A current version from the same batch is corrected in place. A row
   whose current version is newer is left alone. A row that has not changed is not touched.
4. Facts (P2-T2b2, ADR-0058) have one row per source record, updated in place when it changes, unless the row was
   written from a newer batch (an older export loaded late changes nothing).
5. Money (plan D12): where a row's ``currency`` is the organisation's base currency, ``<x>_base_minor`` is the amount
   itself and ``fx_rate_to_base`` is 1. Other currencies wait for a rate source (P2-Q1) and stay empty.
6. ``mapping_spec.compiled`` records the queries, and ``audit_local.event`` the load.

A lock per dataset keeps two loads of one dataset from running at once, and each load shares the replay lock, so
no load runs while a replay rebuilds core (ADR-0068). Any failure rolls the whole load back.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from importlib import resources
from pathlib import Path
from typing import Any

import asyncpg
import duckdb

from dcs_cbm.entities import CBM
from dcs_cbm.model import EntityDef, EntityKind, FieldType, qi
from dcs_transform import duck
from dcs_transform.compiler import CompiledSpec, EntityPlan, TransformError, compile_spec

AUDIT_ACTION = "core.dataset_loaded"
NO_TPS = "0.0.0"  # before the tenant's first Tenant Pipeline Spec version (ADR-0068)
REPLAY_LOCK = "transform:replay"  # a replay holds it, each load shares it (ADR-0068)
STAGE_HEAD: tuple[tuple[str, str], ...] = (
    ("id", "uuid"),
    ("source_pk", "text"),
    ("row_no", "bigint"),
    ("locator", "text"),
    ("reasons", "text[]"),
    ("shown", "text[]"),
    ("attr_values", "text[]"),
)


def field_dictionary() -> dict[str, Any]:
    """The CBM field dictionary this code was built with (``dcs_cbm.codegen``)."""
    text = (resources.files("dcs_cbm") / "generated" / "field_dictionary.json").read_text(encoding="utf-8")
    loaded: dict[str, Any] = json.loads(text)
    return loaded


@dataclass(frozen=True)
class Dataset:
    id: uuid.UUID
    batch_id: uuid.UUID
    source_id: str
    stream: str
    bronze_uri: str
    columns: tuple[str, ...]
    extracted_at: datetime


@dataclass(frozen=True)
class Prepared:
    spec_id: uuid.UUID
    spec_version: int
    dataset: Dataset
    tps_version: str
    compiled: CompiledSpec
    lookups: tuple[
        Dataset, ...
    ] = ()  # the datasets the lookups read, as ``compiled.lookup_datasets`` names them


@dataclass(frozen=True)
class EntityResult:
    entity: str
    staged: int  # stage rows (child rows only where the source row has something for the child)
    quarantined: int
    inserted: int  # new rows, and new versions of changed rows
    versioned: int  # current versions closed by a newer one
    corrected: int  # current versions of the same batch updated in place

    @property
    def unchanged(self) -> int:
        return self.staged - self.quarantined - self.inserted - self.corrected


@dataclass(frozen=True)
class LoadResult:
    spec_id: uuid.UUID
    dataset_id: uuid.UUID
    entities: tuple[EntityResult, ...]


def _json(value: Any) -> Any:
    return json.loads(value) if isinstance(value, str) else value


async def prepare(
    conn: asyncpg.Connection,
    tenant_id: str,
    spec_id: uuid.UUID,
    *,
    entities: Mapping[str, EntityDef] | None = None,
    dictionary: Mapping[str, Any] | None = None,
    trial: bool = False,
) -> Prepared:
    """Read and compile; ``TransformError`` when the spec cannot load this dataset (retrying cannot help).
    ``trial``: a version of any status, for a dry run (ADR-0062); never pass the result to ``load``."""
    spec = await conn.fetchrow(
        "SELECT spec, version, dataset_id FROM mapping.mapping_spec WHERE id = $1", spec_id
    )
    if spec is None:
        raise TransformError(["no such mapping spec"])
    (dataset,) = await _committed(conn, [spec["dataset_id"]]) or (None,)
    if dataset is None:
        raise TransformError(["the dataset's batch is not committed"])
    doc = _json(spec["spec"])
    lookups = await _committed(conn, _lookup_ids(doc))
    tps = await conn.fetchval("SELECT version FROM mapping.tps_version WHERE is_current")
    compiled = compile_spec(
        doc,
        columns=dataset.columns,
        entities=entities if entities is not None else {e.table: e for e in CBM.entities},
        dictionary=dictionary if dictionary is not None else field_dictionary(),
        tenant_id=tenant_id,
        source_id=dataset.source_id,
        stream=dataset.stream,
        trial=trial,
        lookups={str(d.id): d.columns for d in lookups},
    )
    found = {str(d.id): d for d in lookups}
    used = tuple(found[i] for i in compiled.lookup_datasets)
    return Prepared(spec_id, spec["version"], dataset, tps or NO_TPS, compiled, used)


def _lookup_ids(doc: Any) -> list[uuid.UUID]:
    """The datasets a spec's lookups name (the contract checks the rest when the spec compiles)."""
    declared = doc.get("lookups") if isinstance(doc, dict) else None
    ids: list[uuid.UUID] = []
    for item in declared.values() if isinstance(declared, dict) else ():
        try:
            ids.append(uuid.UUID(item["dataset_id"]))
        except (TypeError, KeyError, ValueError):
            continue
    return ids


async def _committed(conn: asyncpg.Connection, ids: Sequence[uuid.UUID]) -> list[Dataset]:
    """The datasets of ``ids`` whose batch is committed, in that order."""
    if not ids:
        return []
    rows = await conn.fetch(
        "SELECT d.id, d.batch_id, d.source_id, d.stream, d.bronze_uri, d.schema_snapshot, b.extracted_at "
        "FROM raw_registry.raw_dataset d JOIN raw_registry.ingestion_batch b ON b.id = d.batch_id "
        "WHERE d.id = ANY($1::uuid[]) AND b.status = 'committed'",
        list(ids),
    )
    by_id: dict[uuid.UUID, Dataset] = {}
    for row in rows:
        snapshot = _json(row["schema_snapshot"])
        columns = tuple(c["name"] for c in snapshot.get("columns", []) if isinstance(c, dict) and "name" in c)
        by_id[row["id"]] = Dataset(
            row["id"],
            row["batch_id"],
            row["source_id"],
            row["stream"],
            row["bronze_uri"],
            columns,
            row["extracted_at"],
        )
    return [by_id[i] for i in dict.fromkeys(ids) if i in by_id]


def local_paths(files: Mapping[str, Sequence[Path]] | None) -> dict[str, list[str]]:
    """Local Parquet files by dataset ID, as DuckDB reads them."""
    return {k: [f.resolve().as_posix() for f in v] for k, v in (files or {}).items()}


def _count(status: str) -> int:
    return int(status.rsplit(" ", 1)[-1])


class _Writer:
    def __init__(
        self,
        conn: asyncpg.Connection,
        prepared: Prepared,
        plan: EntityPlan,
        stage: str,
        base_currency: str | None,
    ) -> None:
        self.conn = conn
        self.p = prepared
        self.plan = plan
        self.stage = stage
        self.base_currency = base_currency
        self.table = f"core.{qi(plan.table)}"
        specs = {f.name: f.spec for f in plan.entity.fields}
        staged = [f.name for f in plan.fields]
        self.money = (
            [n for n in staged if n in specs and specs[n].type is FieldType.MONEY]
            if "currency" in staged
            else []
        )

    def value(self, name: str) -> str:
        v = f's."v_{name}"'
        return f"coalesce({v}, false)" if name == "is_deleted" else v

    @property
    def attributes(self) -> str:
        return "coalesce(jsonb_strip_nulls(jsonb_object($1::text[], s.attr_values)), '{}'::jsonb)"

    def derived(self, param: int) -> list[tuple[str, str]]:
        """D12: the base-currency columns, with the base currency as parameter ``param`` (none without money)."""
        if not self.money:
            return []
        same = f"{self.value('currency')} = ${param}::text"
        return [
            ("fx_rate_to_base", f"CASE WHEN {same} THEN 1 END"),
            *(
                (
                    f"{qi(n.removesuffix('_minor') + '_base_minor')}",
                    f"CASE WHEN {same} THEN {self.value(n)} END",
                )
                for n in self.money
            ),
        ]

    def args(self, *values: Any) -> list[Any]:
        """Query arguments, with the base currency last when the derived columns use it."""
        return [*values, self.base_currency] if self.money else list(values)

    def changed(self, param: int) -> str:
        names = [f.name for f in self.plan.fields]
        derived = self.derived(param)
        old = ", ".join([*(f"c.{qi(n)}" for n in names), *(f"c.{col}" for col, _ in derived), "c.attributes"])
        new = ", ".join([*(self.value(n) for n in names), *(expr for _, expr in derived), self.attributes])
        return f"ROW({old}) IS DISTINCT FROM ROW({new})"

    def sets(self, param: int) -> str:
        names = [f.name for f in self.plan.fields]
        pairs = [*((qi(n), self.value(n)) for n in names), *self.derived(param)]
        return "".join(f"{col} = {expr}, " for col, expr in pairs)

    async def quarantine(self) -> int:
        d = self.p.dataset
        await self.conn.execute(
            f"DELETE FROM core_quarantine.{qi(self.plan.table)} WHERE dataset_id = $1 AND released_at IS NULL",
            d.id,
        )
        status = await self.conn.execute(
            f"INSERT INTO core_quarantine.{qi(self.plan.table)} (core_id, source_id, stream, source_pk, dataset_id, "
            "batch_id, locator, tps_version, mapping_spec_id, field_values, reasons) "
            "SELECT s.id, $2, $3, s.source_pk, $4, $5, s.locator, $6, $7, "
            "coalesce(jsonb_strip_nulls(jsonb_object($1::text[], s.shown)), '{}'::jsonb), "
            "(SELECT jsonb_agg(CASE WHEN strpos(r, ':') > 0 THEN jsonb_build_object('code', split_part(r, ':', 1), "
            "'field', substr(r, strpos(r, ':') + 1)) ELSE jsonb_build_object('code', r) END ORDER BY o) "
            "FROM unnest(s.reasons) WITH ORDINALITY AS u(r, o)) "
            f"FROM {self.stage} s WHERE cardinality(s.reasons) > 0 ORDER BY s.row_no",
            [f.name for f in self.plan.fields],
            d.source_id,
            d.stream,
            d.id,
            d.batch_id,
            self.p.tps_version,
            self.p.spec_id,
        )
        return _count(status)

    async def upsert(self) -> tuple[int, int, int]:
        d = self.p.dataset
        keys = list(self.plan.attribute_keys)
        ok = "cardinality(s.reasons) = 0"
        corrected = await self.conn.execute(
            f"UPDATE {self.table} AS c SET {self.sets(5)}attributes = {self.attributes}, "
            "tps_version = $3, batch_id = $4, ingested_at = now() "
            f"FROM {self.stage} s WHERE {ok} AND c.id = s.id AND c.is_current AND c.valid_from = $2 "
            f"AND {self.changed(5)}",
            *self.args(keys, d.extracted_at, self.p.tps_version, d.batch_id),
        )
        versioned = await self.conn.execute(
            f"UPDATE {self.table} AS c SET valid_to = $2, is_current = false FROM {self.stage} s "
            f"WHERE {ok} AND c.id = s.id AND c.is_current AND c.valid_from < $2 AND {self.changed(3)}",
            *self.args(keys, d.extracted_at),
        )
        columns, values = self.row(source=5, stream=6, base=7)
        inserted = await self.conn.execute(
            f"INSERT INTO {self.table} ({columns}, valid_from, is_current, tps_version, batch_id) SELECT {values}, "
            f"$2, true, $3, $4 FROM {self.stage} s WHERE {ok} AND NOT EXISTS "
            f"(SELECT 1 FROM {self.table} c WHERE c.id = s.id AND c.is_current) ORDER BY s.row_no",
            *self.args(keys, d.extracted_at, self.p.tps_version, d.batch_id, d.source_id, d.stream),
        )
        return _count(inserted), _count(versioned), _count(corrected)

    def row(self, *, source: int, stream: int, base: int) -> tuple[str, str]:
        """A new row's columns and values up to ``source_refs``, with the parameter numbers of its source, stream
        and base currency."""
        names = [f.name for f in self.plan.fields]
        derived = self.derived(base)
        columns = ", ".join(
            ["id", *(qi(n) for n in names), *(c for c, _ in derived), "attributes", "source_refs"]
        )
        values = ", ".join(
            [
                "s.id",
                *(self.value(n) for n in names),
                *(e for _, e in derived),
                self.attributes,
                f"jsonb_build_array(jsonb_build_object('source_id', ${source}::text, 'stream', ${stream}::text, "
                "'source_pk', s.source_pk))",
            ]
        )
        return columns, values

    async def upsert_facts(self) -> tuple[int, int]:
        """One row per source record: changed rows are updated in place, unless a newer batch wrote them."""
        d = self.p.dataset
        keys = list(self.plan.attribute_keys)
        ok = "cardinality(s.reasons) = 0"
        newer = "EXISTS (SELECT 1 FROM raw_registry.ingestion_batch b WHERE b.id = c.batch_id AND b.extracted_at > $2)"
        updated = await self.conn.execute(
            f"UPDATE {self.table} AS c SET {self.sets(5)}attributes = {self.attributes}, "
            "tps_version = $3, batch_id = $4, ingested_at = now() "
            f"FROM {self.stage} s WHERE {ok} AND c.id = s.id AND NOT {newer} AND {self.changed(5)}",
            *self.args(keys, d.extracted_at, self.p.tps_version, d.batch_id),
        )
        columns, values = self.row(source=4, stream=5, base=6)
        inserted = await self.conn.execute(
            f"INSERT INTO {self.table} ({columns}, tps_version, batch_id) SELECT {values}, $2, $3 "
            f"FROM {self.stage} s WHERE {ok} AND NOT EXISTS (SELECT 1 FROM {self.table} c WHERE c.id = s.id) "
            "ORDER BY s.row_no",
            *self.args(keys, self.p.tps_version, d.batch_id, d.source_id, d.stream),
        )
        return _count(inserted), _count(updated)


async def _stage(
    conn: asyncpg.Connection,
    con: duckdb.DuckDBPyConnection,
    plan: EntityPlan,
    stage: str,
    files: Sequence[str],
    batch_rows: int,
) -> int:
    columns = [*STAGE_HEAD, *((f.stage, f.pg_type) for f in plan.fields)]
    body = ", ".join(f'"{name}" {kind}' for name, kind in columns)
    await conn.execute(f"CREATE TEMP TABLE {stage} ({body}) ON COMMIT DROP")
    cursor = await asyncio.to_thread(con.execute, plan.sql, [*plan.params, list(files)])
    staged = 0
    while rows := await asyncio.to_thread(cursor.fetchmany, batch_rows):
        await conn.copy_records_to_table(stage, records=rows, columns=[name for name, _ in columns])
        staged += len(rows)
    return staged


async def load(
    conn: asyncpg.Connection,
    prepared: Prepared,
    files: Sequence[Path],
    workdir: Path,
    *,
    threads: int = 2,
    memory_mb: int = 1024,
    batch_rows: int = 10_000,
    base_currency: str | None = None,
    lookup_files: Mapping[str, Sequence[Path]] | None = None,
) -> LoadResult:
    """Stage the local Bronze ``files`` (inside ``workdir``) and write core, all in one transaction.
    ``base_currency`` is the organisation's (D12); without it no base amount is filled. ``lookup_files``: the local
    Bronze parts of each lookup's dataset, by dataset ID."""
    paths = [f.resolve().as_posix() for f in files]
    if not paths:
        raise TransformError(["no Bronze parts"])
    con = duck.connect(workdir, threads=threads, memory_mb=memory_mb)
    results: list[EntityResult] = []
    try:
        prepared.compiled.stage_lookups(con, local_paths(lookup_files))
        async with conn.transaction():
            d = prepared.dataset
            await conn.execute("SELECT pg_advisory_xact_lock_shared(hashtextextended($1, 0))", REPLAY_LOCK)
            await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", f"transform:{d.id}")
            for i, plan in enumerate(prepared.compiled.entities):
                stage = f"dcs_stage_{i}"
                staged = await _stage(conn, con, plan, stage, paths, batch_rows)
                writer = _Writer(conn, prepared, plan, stage, base_currency)
                quarantined = await writer.quarantine()
                if plan.entity.meta.kind is EntityKind.DIMENSION:
                    inserted, versioned, corrected = await writer.upsert()
                else:
                    (inserted, corrected), versioned = await writer.upsert_facts(), 0
                results.append(EntityResult(plan.table, staged, quarantined, inserted, versioned, corrected))
                # A replay runs every load in one transaction (ADR-0068): the next load stages under this name again.
                await conn.execute(f"DROP TABLE {stage}")
            document = json.dumps(prepared.compiled.document(), sort_keys=True)
            await conn.execute(
                "UPDATE mapping.mapping_spec SET compiled = $2::jsonb WHERE id = $1 "
                "AND compiled IS DISTINCT FROM $2::jsonb",
                prepared.spec_id,
                document,
            )
            details = {
                "spec_id": str(prepared.spec_id),
                "spec_version": prepared.spec_version,
                "batch_id": str(d.batch_id),
                "tps_version": prepared.tps_version,
                **({"lookups": [str(x.id) for x in prepared.lookups]} if prepared.lookups else {}),
                "entities": {
                    r.entity: {
                        "staged": r.staged,
                        "quarantined": r.quarantined,
                        "inserted": r.inserted,
                        "versioned": r.versioned,
                        "corrected": r.corrected,
                    }
                    for r in results
                },
            }
            await conn.execute(
                "INSERT INTO audit_local.event (actor_type, actor_id, action, target_type, target_id, details) "
                "VALUES ('system', 'transform-worker', $1, 'raw_dataset', $2, $3::jsonb)",
                AUDIT_ACTION,
                str(d.id),
                json.dumps(details),
            )
    finally:
        con.close()
    return LoadResult(prepared.spec_id, prepared.dataset.id, tuple(results))

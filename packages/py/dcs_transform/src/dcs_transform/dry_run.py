"""A Mapping Spec's dry run on sample rows (SPEC §6.4 step 4; P2-T7, ADR-0062).

The compiled spec runs, as it would load, over a sample of the dataset's Bronze rows (``sample``: the first
``SAMPLE_ROWS``, in row order) in the same locked DuckDB as a load (``duck.connect``). Nothing is written anywhere:
the stage rows are counted and checked.

**Assertions**, each with a reason a person can act on (no cell values in it):

* ``values_parse``: of each typed field's source values (dates, numbers, yes/no, codes), at least ``threshold``
  parse and are allowed (the SPEC's "dates parse ≥ 98 %", for every typed field).
* ``keys_unique``: every sample row of the target has a source key, and no two share one.
* ``rows_load``: at least ``threshold`` of the target's rows (after row filters) load; the rest would be quarantined.
* ``totals_reconcile``: for each amount field, the loaded rows carry at least ``threshold`` of the amount the
  sample's rows carry, and the first or last row with an amount is not the total of all the others (at least
  ``TOTAL_OF`` of them: a total row loaded as data counts everything twice; a row filter drops it).

``DryRun.summary`` is what may travel and be stored (counts, field names, results). ``preview`` rows hold the sample's
values before and after the mapping, for the Mapping Workbench only (D11): they never go into a workflow's history.
After the mapping, a protected field (§8.6, ADR-0069) shows what core would hold: a secret's last characters, a
pseudonym. A spec whose IDs are keyed needs the tenant's ``keys`` to run at all.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq

from dcs_cbm.model import FieldType
from dcs_dsl import DslType
from dcs_transform import duck
from dcs_transform.compiler import (
    LOCATOR,
    PARSED,
    ROW_NUMBER,
    CompiledSpec,
    EntityPlan,
    Protect,
    TransformError,
)
from dcs_transform.protect import Keys, hint, pseudonym

SAMPLE_ROWS = 1000  # SPEC §6.4; the panel's default (fuel_lines.dry_run_sample_rows)
THRESHOLD = 0.98  # the panel's default (fuel_lines.dry_run_pass_percent)
TOTAL_OF = 4  # a total row adds up at least this many other amounts: fewer agree by chance (100 + 200 = 300)
CHECKED_CODES = ("unreadable", "not_allowed", "out_of_range")  # a present value that does not fit its field
ASSERTIONS = ("values_parse", "keys_unique", "rows_load", "totals_reconcile")


def rows_in(path: Path) -> int:
    """How many rows a Parquet file holds (its footer says, nothing else is read)."""
    return int(pq.ParquetFile(path).metadata.num_rows)


def sample(files: Sequence[Path], out: Path, rows: int = SAMPLE_ROWS) -> int:
    """The first ``rows`` rows of ``files`` (Bronze parts, in order) as one Parquet file; how many there were."""
    batches: list[pa.RecordBatch] = []
    schema: pa.Schema | None = None
    left = rows
    for path in files:
        parquet = pq.ParquetFile(path)
        schema = schema or parquet.schema_arrow
        for batch in parquet.iter_batches(batch_size=min(max(left, 1), 65_536)):
            batches.append(batch.slice(0, left))
            left -= min(left, batch.num_rows)
            if left == 0:
                break
        if left == 0:
            break
    if schema is None:
        raise ValueError("no Bronze parts to sample")
    table = pa.Table.from_batches(batches, schema=schema)
    pq.write_table(table, out)
    return int(table.num_rows)


@dataclass(frozen=True)
class FieldCheck:
    field: str
    present: int  # sample rows with a source value for the field
    misfits: int  # of those, values that did not parse or are not allowed

    @property
    def share(self) -> float:
        return 1.0 if self.present == 0 else (self.present - self.misfits) / self.present


@dataclass(frozen=True)
class Total:
    field: str
    read: int  # the amount (minor units) over every row whose value parsed
    loaded: int  # over the rows that load
    total_row: int | None  # the row number of a row that is the total of all the others

    @property
    def share(self) -> float:
        return 1.0 if self.read == 0 else 1 - abs(self.read - self.loaded) / abs(self.read)


@dataclass(frozen=True)
class EntityRun:
    entity: str
    rows: int  # stage rows: the sample's rows after row filters (a child: the rows that create one)
    loaded: int
    reasons: Mapping[str, int]  # quarantine code -> rows
    fields: tuple[FieldCheck, ...]  # typed fields only
    totals: tuple[Total, ...]  # amount fields only


@dataclass(frozen=True)
class Assertion:
    name: str
    passed: bool
    reasons: tuple[str, ...]  # why it failed; no cell values


@dataclass(frozen=True)
class PreviewRow:
    row_no: int
    before: Mapping[str, str | None]  # the Bronze columns as read
    after: Mapping[str, str | None]  # the target's fields as they would load
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class DryRun:
    sample_rows: int
    entities: tuple[EntityRun, ...]  # the target first
    assertions: tuple[Assertion, ...]
    preview: tuple[PreviewRow, ...] = field(default=(), repr=False)

    @property
    def passed(self) -> bool:
        return all(a.passed for a in self.assertions)

    def summary(self) -> dict[str, Any]:
        """The run without any cell value: what a workflow passes on and a spec version keeps."""
        return {
            "passed": self.passed,
            "sample_rows": self.sample_rows,
            "assertions": [
                {"name": a.name, "passed": a.passed, "reasons": list(a.reasons)} for a in self.assertions
            ],
            "entities": [
                {
                    "entity": e.entity,
                    "rows": e.rows,
                    "loaded": e.loaded,
                    "reasons": dict(sorted(e.reasons.items())),
                    "fields": [
                        {"field": f.field, "present": f.present, "misfits": f.misfits} for f in e.fields
                    ],
                    "totals": [
                        {"field": t.field, "read": t.read, "loaded": t.loaded, "total_row": t.total_row}
                        for t in e.totals
                    ],
                }
                for e in self.entities
            ],
        }


def _percent(share: float) -> str:
    return f"{share * 100:.1f} %"


def _rows(n: int) -> str:
    return "1 row" if n == 1 else f"{n} rows"


def _stage(
    con: duckdb.DuckDBPyConnection, plan: EntityPlan, files: list[str], table: str, keys: Keys | None
) -> None:
    con.execute(f"CREATE TEMP TABLE {table} AS {plan.sql}", plan.arguments(files, keys))


def _entity_run(con: duckdb.DuckDBPyConnection, plan: EntityPlan, table: str) -> EntityRun:
    rows, loaded = con.execute(f"SELECT count(*), count_if(len(reasons) = 0) FROM {table}").fetchone() or (
        0,
        0,
    )
    reasons = dict(
        con.execute(
            f"SELECT r, count(*) FROM (SELECT unnest(reasons) AS r FROM {table}) GROUP BY r"
        ).fetchall()
    )
    kinds = {f.name: f.type for f in plan.entity.fields}
    checks: list[FieldCheck] = []
    totals: list[Total] = []
    for staged in plan.fields:
        if staged.type not in PARSED and kinds.get(staged.name) not in (
            FieldType.ENUM,
            FieldType.COUNTRY,
            FieldType.CURRENCY,
        ):
            continue
        misfits = sum(reasons.get(f"{code}:{staged.name}", 0) for code in CHECKED_CODES)
        unread = reasons.get(f"unreadable:{staged.name}", 0)
        (values,) = con.execute(f'SELECT count("{staged.stage}") FROM {table}').fetchone() or (0,)
        if values + unread:
            checks.append(FieldCheck(staged.name, values + unread, misfits))
        if kinds.get(staged.name) is FieldType.MONEY and staged.type is DslType.INT:
            totals.append(_total(con, table, staged.name, staged.stage))
    return EntityRun(plan.table, rows, loaded, reasons, tuple(checks), tuple(totals))


def _total(con: duckdb.DuckDBPyConnection, table: str, name: str, column: str) -> Total:
    v = f'"{column}"'
    read, loaded, count = con.execute(
        f"SELECT coalesce(sum({v}), 0), coalesce(sum({v}) FILTER (len(reasons) = 0), 0), count({v}) FROM {table}"
    ).fetchone() or (0, 0, 0)
    total_row = None
    if count > TOTAL_OF and read != 0:  # where a grand total sits: the first or the last row with an amount
        found = con.execute(
            f"WITH ends AS (SELECT min(row_no) AS a, max(row_no) AS z FROM {table} WHERE {v} IS NOT NULL)\n"
            f"SELECT row_no FROM {table}, ends WHERE row_no IN (a, z) AND 2 * {v} = ? ORDER BY row_no DESC LIMIT 1",
            [int(read)],
        ).fetchone()
        total_row = int(found[0]) if found else None
    return Total(name, int(read), int(loaded), total_row)


def _assertions(sampled: int, runs: Sequence[EntityRun], threshold: float) -> tuple[Assertion, ...]:
    target = runs[0]
    parse = [
        f"{run.entity}.{f.field}: {f.present - f.misfits} of {f.present} values parse ({_percent(f.share)})"
        for run in runs
        for f in run.fields
        if f.share < threshold
    ]
    missing, duplicate = target.reasons.get("missing_key", 0), target.reasons.get("duplicate_key", 0)
    keys = [
        f"{_rows(n)} {what}"
        for n, what in ((missing, "without a source key"), (duplicate, "with the source key of a later row"))
        if n
    ]
    rows_share = 1.0 if target.rows == 0 else target.loaded / target.rows
    load: list[str] = []
    if sampled and not target.rows:
        load.append(f"the row filters leave none of the {sampled} sample rows")
    elif rows_share < threshold:
        load.append(
            f"{target.loaded} of {target.rows} rows load ({_percent(rows_share)}); the rest would be quarantined"
        )
    totals: list[str] = []
    for run in runs:
        for t in run.totals:
            if t.share < threshold:
                totals.append(
                    f"{run.entity}.{t.field}: the loaded rows carry {_percent(t.share)} of the amount"
                )
            if t.total_row is not None:
                totals.append(
                    f"{run.entity}.{t.field}: row {t.total_row} is the total of the others; filter it out"
                )
    return (
        Assertion("values_parse", not parse, tuple(parse)),
        Assertion("keys_unique", not keys, tuple(keys)),
        Assertion("rows_load", not load, tuple(load)),
        Assertion("totals_reconcile", not totals, tuple(totals)),
    )


def _shown(plan: EntityPlan, keys: Keys | None, values: Sequence[Any]) -> dict[str, Any]:
    """The target's fields of one stage row as core would hold them."""
    out: dict[str, Any] = {}
    for f, v in zip(plan.fields, values, strict=True):
        if v is not None and f.protect is Protect.SECRET:
            v = hint(v)
        elif v is not None and f.protect is Protect.PSEUDONYM:
            v = None if keys is None else pseudonym(keys, f"{plan.table}.{f.name}", v)
        out[f.name] = v
    return out


def _preview(
    con: duckdb.DuckDBPyConnection,
    plan: EntityPlan,
    table: str,
    files: list[str],
    rows: int,
    keys: Keys | None,
) -> tuple[PreviewRow, ...]:
    source = con.execute(f'SELECT * FROM read_parquet(?) ORDER BY "{ROW_NUMBER}" LIMIT ?', [files, rows])
    names = [d[0] for d in source.description or ()]
    before = {
        int(r[names.index(ROW_NUMBER)]): {
            n: (None if v is None else str(v))
            for n, v in zip(names, r, strict=True)
            if n not in (ROW_NUMBER, LOCATOR)
        }
        for r in source.fetchall()
    }
    stages = [f.stage for f in plan.fields]
    picked = ", ".join(f'CAST("{s}" AS VARCHAR)' for s in stages)
    found = con.execute(
        f"SELECT row_no, reasons{', ' + picked if picked else ''} FROM {table} WHERE row_no <= ? ORDER BY row_no",
        [max(before, default=0)],
    ).fetchall()
    after: dict[int, tuple[tuple[str, ...], dict[str, Any]]] = {}
    for r in found:  # an unpivoted source row has several: the first is shown
        if int(r[0]) not in after:
            after[int(r[0])] = (tuple(r[1]), _shown(plan, keys, r[2:]))
    return tuple(
        PreviewRow(n, values, after.get(n, ((), {}))[1], after.get(n, ((), {}))[0])
        for n, values in before.items()
    )


def dry_run(
    compiled: CompiledSpec,
    sample_file: Path,
    workdir: Path,
    *,
    threshold: float = THRESHOLD,
    preview: int = 0,
    threads: int = 1,
    memory_mb: int = 512,
    lookup_files: Mapping[str, Sequence[Path]] | None = None,
    keys: Keys | None = None,
) -> DryRun:
    """Run ``compiled`` over ``sample_file`` (``sample``'s output, inside ``workdir``) and check the result.
    ``preview``: how many rows to show before and after (0: none, for anything that is passed on). ``lookup_files``:
    the whole Bronze of each lookup's dataset, by dataset ID (a lookup reads all of it, not a sample). ``keys``: the
    tenant's (``dcs_transform.protect``), for keyed IDs and pseudonyms in the preview.
    ``TransformError`` when DuckDB cannot run it: the same rows would fail the same way again."""
    files = [sample_file.resolve().as_posix()]
    con = duck.connect(workdir, threads=threads, memory_mb=memory_mb)
    try:
        compiled.stage_lookups(
            con, {k: [f.resolve().as_posix() for f in v] for k, v in (lookup_files or {}).items()}
        )
        (count,) = con.execute("SELECT count(*) FROM read_parquet(?)", [files]).fetchone() or (0,)
        runs: list[EntityRun] = []
        for i, plan in enumerate(compiled.entities):
            _stage(con, plan, files, f"stage_{i}", keys)
            runs.append(_entity_run(con, plan, f"stage_{i}"))
        shown = _preview(con, compiled.entities[0], "stage_0", files, preview, keys) if preview else ()
    except duckdb.Error as exc:  # its message may quote a value: only the class is passed on
        raise TransformError([f"the dry run failed ({type(exc).__name__})"]) from None
    finally:
        con.close()
    return DryRun(int(count), tuple(runs), _assertions(int(count), runs, threshold), shown)

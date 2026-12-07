"""The CBM generator (SPEC §6.3, ADR-0041): one model, four outputs that cannot drift apart.

* the tenant migration for ``core``, ``core_quarantine`` and ``engine_api_v1`` (``--migration <slug>``), written as
  literal SQL from the difference between the model and ``generated/schema.lock.json``, the state the existing
  migrations create. Only additive changes are generated (new entities, new nullable columns, wider enums); anything
  else needs ``core_v2`` and an ADR, and is refused;
* the field dictionary for mapping (``generated/field_dictionary.json``, contract ``cbm_field_dictionary.v1``);
* the TypeScript types (``packages/ts/cbm/src/generated/cbm.ts``);
* the ``engine_api_v1`` views, inside the migration: explicit column lists, no personal data, new columns appended.

``python -m dcs_cbm.codegen`` rewrites the dictionary and the TS file (``make codegen``); ``--check`` fails when a
generated file is stale or the model needs a migration (CI).
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from dcs_cbm import sql
from dcs_cbm.model import (
    MAPPABLE_COMMON,
    NAME,
    VIEW_HEAD,
    Cbm,
    CbmError,
    CbmField,
    Column,
    Domain,
    EntityDef,
    FieldDef,
    FieldType,
    Pii,
)

LOCK_VERSION = 1
DICTIONARY_VERSION = "1.0"
MODEL_VERSION = "1.0"  # the CBM line (not the tenant schema version): changes are additive within it (§6.3)
PACKAGE = Path(__file__).resolve().parent
GENERATED = PACKAGE / "generated"
LOCK_FILE = GENERATED / "schema.lock.json"
DICTIONARY_FILE = GENERATED / "field_dictionary.json"
VERSIONS = PACKAGE / "migrations" / "versions"
TS_FILE = Path("packages") / "ts" / "cbm" / "src" / "generated" / "cbm.ts"
LINE = 110


def dump_json(doc: Any) -> str:
    return json.dumps(doc, indent=2, ensure_ascii=False) + "\n"


# ------------------------------------------------------------------------------------------------ lock


def column_state(col: Column) -> dict[str, Any]:
    state: dict[str, Any] = {"name": col.name, "type": col.sql_type}
    if col.not_null:
        state["not_null"] = True
    if col.default is not None:
        state["default"] = col.default
    if col.check is not None:
        state["check"] = col.check
    if col.values:
        state["values"] = list(col.values)
    return state


def view_columns(entity: EntityDef, locked: Sequence[str] | None) -> list[str]:
    """The view's columns: the locked ones still allowed, in their order, then new allowed columns in model order.
    ``diff`` refuses a locked column that is missing here."""
    eligible = [c.name for c in entity.columns if c.view_eligible]
    current = (
        [c for c in locked if c in VIEW_HEAD or c in eligible] if locked is not None else list(VIEW_HEAD)
    )
    return current + [c for c in eligible if c not in current]


def desired_state(cbm: Cbm, lock: dict[str, Any] | None) -> dict[str, Any]:
    """The lock the model asks for (without ``revision``, which the migration that creates it sets)."""
    locked = (lock or {}).get("entities", {})
    return {
        "lock_version": LOCK_VERSION,
        "quarantine": [{"name": c.name, "sql": c.sql} for c in sql.QUARANTINE_COLUMNS],
        "entities": {
            e.table: {
                "kind": e.meta.kind.value,
                "columns": [column_state(c) for c in e.columns],
                "view": view_columns(e, locked.get(e.table, {}).get("view")),
            }
            for e in cbm.entities
        },
    }


def read_lock(path: Path = LOCK_FILE) -> dict[str, Any] | None:
    if not path.exists():
        return None
    loaded: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return loaded


def lock_matches(lock: dict[str, Any] | None, desired: dict[str, Any]) -> bool:
    return lock is not None and {k: v for k, v in lock.items() if k != "revision"} == desired


# ------------------------------------------------------------------------------------------------ diff


@dataclass
class Plan:
    upgrade: list[str] = field(default_factory=list)
    downgrade: list[str] = field(default_factory=list)  # in the order it runs
    summary: list[str] = field(default_factory=list)

    @property
    def empty(self) -> bool:
        return not self.upgrade


def _entity_changes(entity: EntityDef, old: dict[str, Any], new: dict[str, Any], problems: list[str]) -> Plan:
    t = entity.table
    plan = Plan()
    if old["kind"] != new["kind"]:
        problems.append(f"{t}: kind changes from {old['kind']} to {new['kind']}")
        return plan
    new_cols = {c["name"]: c for c in new["columns"]}
    old_cols = {c["name"]: c for c in old["columns"]}
    for name, was in old_cols.items():
        now = new_cols.get(name)
        if now is None:
            problems.append(f"{t}.{name}: removed or renamed")
            continue
        for key in ("type", "not_null", "default"):
            if was.get(key) != now.get(key):
                problems.append(f"{t}.{name}: {key} changes from {was.get(key)!r} to {now.get(key)!r}")
        if was.get("check") != now.get("check"):
            if was.get("values") and now.get("values") and set(was["values"]) <= set(now["values"]):
                plan.upgrade += sql.replace_check(t, name, now["check"])
                plan.downgrade += sql.replace_check(t, name, was["check"])
                more = sorted(set(now["values"]) - set(was["values"]))
                plan.summary.append(f"{t}.{name}: new values {', '.join(more)}")
            else:
                problems.append(f"{t}.{name}: the check changes and does not only add enum values")
    for name in old["view"]:
        if name not in new["view"]:
            problems.append(f"{t}.{name}: would leave engine_api_v1")
    added = [entity.column(n) for n in new_cols if n not in old_cols]
    for col in added:
        if col.not_null and col.default is None:
            problems.append(f"{t}.{col.name}: a new column must allow empty values or have a default")
        plan.upgrade += sql.add_column(t, col)
        plan.summary.append(f"{t}.{col.name}: new column")
    if old["view"] != new["view"]:
        plan.upgrade.append(sql.view(entity, new["view"]))
        plan.downgrade.insert(0, sql.drop_view(t))
        plan.downgrade += [sql.drop_column(t, col.name) for col in reversed(added)]
        plan.downgrade.append(sql.view(entity, old["view"]))
    else:
        plan.downgrade += [sql.drop_column(t, col.name) for col in reversed(added)]
    return plan


def diff(cbm: Cbm, lock: dict[str, Any] | None, desired: dict[str, Any]) -> Plan:
    """The statements that take a tenant DB from ``lock`` to ``desired``; ``CbmError`` for a breaking change."""
    problems: list[str] = []
    old_entities: dict[str, Any] = (lock or {}).get("entities", {})
    if lock is not None and lock.get("quarantine") != desired["quarantine"]:
        problems.append(
            "the core_quarantine layout changed: write that migration by hand and update the lock"
        )
    for table in old_entities:
        if table not in desired["entities"]:
            problems.append(f"{table}: removed or renamed")
    plan = Plan()
    downgrades: list[list[str]] = []
    created: list[str] = []
    for entity in cbm.entities:
        new = desired["entities"][entity.table]
        old = old_entities.get(entity.table)
        if old is None:
            plan.upgrade += sql.create_core_table(entity)
            plan.upgrade += sql.create_quarantine_table(entity.table)
            plan.upgrade.append(sql.view(entity, new["view"]))
            downgrades.append([sql.drop_view(entity.table), *sql.drop_tables(entity.table)])
            created.append(entity.table)
            continue
        changes = _entity_changes(entity, old, new, problems)
        plan.upgrade += changes.upgrade
        plan.summary += changes.summary
        downgrades.append(changes.downgrade)
    if problems:
        raise CbmError([*problems, "breaking changes need core_v2 and an ADR (SPEC §6.3)"])
    if created:
        plan.summary.insert(0, f"new entities: {', '.join(created)}")
    plan.downgrade = [s for steps in reversed(downgrades) for s in steps]
    return plan


# ------------------------------------------------------------------------------------------------ migration


def latest_revision(versions: Path = VERSIONS) -> int:
    numbers = [int(p.name[:4]) for p in versions.glob("[0-9][0-9][0-9][0-9]_*.py")]
    return max(numbers, default=0)


def _statement(stmt: str) -> str:
    if "\\" in stmt or '"""' in stmt:
        raise ValueError("generated SQL never contains backslashes or triple quotes")
    one = f'    op.execute("{stmt}")'
    if "\n" not in stmt and '"' not in stmt and len(one) <= LINE:
        return one
    body = "\n".join(f"        {line}" if line else "" for line in stmt.split("\n"))
    return f'    op.execute(\n        """\n{body}\n        """\n    )'


def render_migration(revision: str, down: str, slug: str, plan: Plan, today: dt.date) -> str:
    summary = "\n".join(f"* {line}" for line in plan.summary)
    upgrade = "\n".join(_statement(s) for s in plan.upgrade)
    downgrade = "\n".join(_statement(s) for s in plan.downgrade) or "    pass"
    return f'''"""CBM tables, quarantine tables and engine views (SPEC §6.3, §11.2; ADR-0041).

Generated by ``python -m dcs_cbm.codegen --migration {slug}`` from the models in ``dcs_cbm.entities``; do not edit
by hand: change the models and generate the next migration.

{summary}

Revision ID: {revision}
Revises: {down}
Create Date: {today.isoformat()}
"""

from __future__ import annotations

from alembic import op

revision = "{revision}"
down_revision = "{down}"
branch_labels = None
depends_on = None


def upgrade() -> None:
{upgrade}


def downgrade() -> None:
{downgrade}
'''


# ------------------------------------------------------------------------------------------------ dictionary


def _field_entry(name: str, spec: CbmField, values: Sequence[str], columns: Sequence[str]) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "name": name,
        "type": spec.type.value,
        "description": spec.description,
        "synonyms": list(spec.synonyms),
        "pii": spec.pii.value,
        "needed": spec.needed,
        "required": spec.required,
    }
    if spec.semantic is not None:
        entry["semantic"] = spec.semantic
    if values:
        entry["values"] = list(values)
    if spec.ref is not None:
        entry["ref"] = spec.ref
    if spec.precision is not None:
        entry["precision"] = spec.precision
        entry["scale"] = spec.scale or 0
    entry["columns"] = list(columns)
    return entry


def _entity_entry(e: EntityDef) -> dict[str, Any]:
    return {
        "name": e.table,
        "label": e.meta.label,
        "domain": e.meta.domain.value,
        "kind": e.meta.kind.value,
        "description": e.meta.description,
        "synonyms": list(e.meta.synonyms),
        "fields": [_field_entry(f.name, f.spec, f.values, [c.name for c in f.columns]) for f in e.fields],
    }


def field_dictionary(cbm: Cbm, revision: str) -> dict[str, Any]:
    """What mapping may target (§6.4): every entity and field with type, synonyms, PII class and stored columns."""
    return {
        "dictionary_version": DICTIONARY_VERSION,
        "cbm_version": MODEL_VERSION,
        "schema_revision": revision,
        "common_fields": [_field_entry(n, s, (), [n]) for n, s in MAPPABLE_COMMON.items()],
        "entities": [_entity_entry(e) for e in cbm.entities],
    }


def check_dictionary(doc: dict[str, Any]) -> None:
    from dcs_contracts.cbm_field_dictionary import validate_dictionary

    validate_dictionary(doc)


# ------------------------------------------------------------------------------------------------ TypeScript


def _js(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def _pascal(table: str) -> str:
    return "".join(part.capitalize() for part in table.split("_"))


def _ts_column_type(col: Column) -> str:
    if col.name == "source_refs":
        return "SourceRef[]"
    if col.name == "attributes":
        return "Record<string, unknown>"
    return col.ts_type if col.not_null else f"{col.ts_type} | null"


def _ts_field(f: FieldDef) -> str:
    parts = [
        f"type: {_js(f.type.value)}",
        f"description: {_js(f.spec.description)}",
        f"pii: {_js(f.spec.pii.value)}",
    ]
    parts.append(f"needed: {_js(f.spec.needed)}")
    if f.values:
        parts.append(f"values: {_js(list(f.values))}")
    if f.spec.ref is not None:
        parts.append(f"ref: {_js(f.spec.ref)}")
    line = f"      {f.name}: {{ {', '.join(parts)} }},"
    if len(line) <= LINE:
        return line
    inner = "\n".join(f"        {p}," for p in parts)
    return f"      {f.name}: {{\n{inner}\n      }},"


def typescript(cbm: Cbm, revision: str) -> str:
    names = [e.table for e in cbm.entities]
    out = [
        "// Generated by `python -m dcs_cbm.codegen` from the CBM models in packages/py/dcs_cbm (SPEC §6.3).",
        "// Do not edit: change the models and run `make codegen`.",
        "",
        f"export const CBM_MODEL_VERSION = {_js(MODEL_VERSION)};",
        f"export const CBM_SCHEMA_REVISION = {_js(revision)};",
        "",
        f"export type CbmDomain = {' | '.join(_js(d.value) for d in Domain)};",
        f"export type CbmEntityName = {' | '.join(_js(n) for n in names)};",
        f"export type CbmFieldType = {' | '.join(_js(t.value) for t in FieldType)};",
        f"export type PiiClass = {' | '.join(_js(p.value) for p in Pii)};",
        "",
        "export interface SourceRef {",
        "  source_id: string;",
        "  stream: string;",
        "  source_pk: string;",
        "}",
        "",
    ]
    for e in cbm.entities:
        out.append(f"/** {e.meta.description} */")
        out.append(f"export interface {_pascal(e.table)}Row {{")
        for col in e.columns:
            if col.api:
                out.append(f"  /** {col.description} */")
                out.append(f"  {col.name}: {_ts_column_type(col)};")
        out += ["}", ""]
    out.append("export interface CbmRows {")
    out += [f"  {n}: {_pascal(n)}Row;" for n in names]
    out += [
        "}",
        "",
        "export interface CbmFieldInfo {",
        "  readonly type: CbmFieldType;",
        "  readonly description: string;",
        "  readonly pii: PiiClass;",
        "  readonly needed: boolean;",
        "  readonly values?: readonly string[];",
        "  readonly ref?: CbmEntityName;",
        "}",
        "",
        "export interface CbmEntityInfo {",
        "  readonly label: string;",
        "  readonly domain: CbmDomain;",
        '  readonly kind: "dimension" | "fact";',
        "  readonly description: string;",
        "  readonly fields: Readonly<Record<string, CbmFieldInfo>>;",
        "}",
        "",
        "export const CBM_ENTITIES: Readonly<Record<CbmEntityName, CbmEntityInfo>> = {",
    ]
    for e in cbm.entities:
        out += [
            f"  {e.table}: {{",
            f"    label: {_js(e.meta.label)},",
            f"    domain: {_js(e.meta.domain.value)},",
            f"    kind: {_js(e.meta.kind.value)},",
            f"    description: {_js(e.meta.description)},",
            "    fields: {",
            *(_ts_field(f) for f in e.fields),
            "    },",
            "  },",
        ]
    out += ["};", ""]
    return "\n".join(out)


# ------------------------------------------------------------------------------------------------ files


@dataclass(frozen=True)
class Outputs:
    dictionary: str
    typescript: str


def outputs(cbm: Cbm, lock: dict[str, Any]) -> Outputs:
    revision = str(lock["revision"])
    doc = field_dictionary(cbm, revision)
    check_dictionary(doc)
    return Outputs(dump_json(doc), typescript(cbm, revision))


def _write(path: Path, text: str) -> bool:
    if path.exists() and path.read_text(encoding="utf-8") == text:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    return True


def _stale(path: Path, text: str) -> bool:
    return not path.exists() or path.read_text(encoding="utf-8") != text


def run(
    cbm: Cbm,
    root: Path,
    *,
    check: bool = False,
    migration: str | None = None,
    today: dt.date | None = None,
    lock_file: Path = LOCK_FILE,
    dictionary_file: Path = DICTIONARY_FILE,
    versions: Path = VERSIONS,
) -> list[str]:
    """Do one generator run; returns what it did or found (one line each). Raises ``CbmError`` on a model problem
    and ``SystemExit`` with a message for ``--check`` failures."""
    lock = read_lock(lock_file)
    desired = desired_state(cbm, lock)
    report: list[str] = []
    if migration is not None:
        plan = diff(cbm, lock, desired)
        if plan.empty:
            report.append("the model matches the lock: no migration needed")
        else:
            down = latest_revision(versions)
            revision = f"{down + 1:04d}"
            path = versions / f"{revision}_{migration}.py"
            text = render_migration(
                revision, f"{down:04d}", migration, plan, today or dt.datetime.now(dt.UTC).astimezone().date()
            )
            _write(path, text)
            lock = {"lock_version": LOCK_VERSION, "revision": revision, **desired}
            _write(lock_file, dump_json(lock))
            report.append(f"wrote {path.name} and the lock ({len(plan.upgrade)} statements)")
            report.append(
                "add the revision to SCHEMA_VERSIONS in dcs_cbm/migrate.py (the control worker rolls it out)"
            )
    elif not lock_matches(lock, desired):
        diff(cbm, lock, desired)  # a breaking change raises here with the reasons
        raise SystemExit("the CBM models changed: run `python -m dcs_cbm.codegen --migration <slug>`")
    if lock is None:  # only before the first migration, and then the branch above has already exited
        raise SystemExit("no schema lock: run `python -m dcs_cbm.codegen --migration <slug>`")
    out = outputs(cbm, lock)
    targets = ((dictionary_file, out.dictionary), (root / TS_FILE, out.typescript))
    if check:
        stale = [str(p) for p, text in targets if _stale(p, text)]
        if stale:
            raise SystemExit(f"generated CBM files are stale: {', '.join(stale)}; run `make codegen`")
        report.append("CBM generated files are up to date")
        return report
    for path, text in targets:
        report.append(f"{'wrote' if _write(path, text) else 'unchanged'} {path.name}")
    return report


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m dcs_cbm.codegen", description=__doc__.split("\n\n", 1)[0]
    )
    parser.add_argument("--check", action="store_true", help="fail when a generated file is stale (CI)")
    parser.add_argument(
        "--migration", metavar="SLUG", help="write the next tenant migration for model changes"
    )
    parser.add_argument(
        "--root", type=Path, default=Path.cwd(), help="repository root (default: current directory)"
    )
    args = parser.parse_args(argv)
    if args.migration is not None and not NAME.match(args.migration):
        parser.error("the slug is lower snake case")
    from dcs_cbm.entities import CBM

    try:
        for line in run(CBM, args.root, check=args.check, migration=args.migration):
            print(line)
    except CbmError as exc:
        print("\n".join(exc.problems), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

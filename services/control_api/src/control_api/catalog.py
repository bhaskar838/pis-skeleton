"""The connector catalog (P4-T2a, ADR-0128): every system DCS knows of, and how its data can be reached.

The release's truth is ``catalog/`` at the repository's root (``/app/catalog`` in the image; ``DCS_CATALOG_DIR``):
``schema.json``, a catalog entry v1, and one ``seed/<id>.yaml`` per system. ``read`` checks every seed against the
schema and what a schema cannot say (the ID is the file's name; no name means two systems). ``load`` writes them into
``connector_catalog`` at every deploy (``control_api.bootstrap``) as the owner in platform scope: a changed seed is
written again, an unchanged one left as it is, and an entry the release no longer carries is kept, ``in_release``
false, so what points at it still resolves. ``enabled`` is the operator's (M-04) and never written here.

``search`` (``GET /v1/catalog``) compares the typed words with each entry's names by trigram (``similarity`` and
``word_similarity``) and with its words (names, categories, objects) by text search, among the entries in the release
and enabled. ``render_coverage`` writes ``docs/research/connector_coverage.md`` from the seeds
(``scripts/catalog_coverage.py``), so the two never disagree. An entry without evidence (``verified_source`` and
``verified_at``) is a hypothesis: shown as such, and never counted as researched (plan D11).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import unicodedata
import uuid
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Final

import yaml
from jsonschema import Draft202012Validator
from sqlalchemy import text

from control_api.schemas import (
    CatalogApiOut,
    CatalogEntryOut,
    CatalogEntrySummaryOut,
    CatalogFileOut,
)
from control_api.state import AppState
from dcs_common.problem import not_found

CATALOG_DIR_ENV: Final = "DCS_CATALOG_DIR"
SCHEMA_FILE: Final = "schema.json"
SEED_DIR: Final = "seed"
MATCH_FLOOR: Final = 0.3  # a name's trigram score below which it does not match what was typed
COVERAGES: Final = ("FULL", "PARTIAL", "EVENTS_ONLY", "EXPORT_ONLY", "NONE")
CHANNELS: Final = ("api", "file", "browser", "bridge", "database")


class CatalogError(ValueError):
    """Seeds that do not keep to the schema or to each other; one line per problem, by file and pointer."""

    def __init__(self, problems: Sequence[str]) -> None:
        super().__init__("\n".join(problems))
        self.problems = list(problems)


def normalise(name: str) -> str:
    """A name as a search compares it: case and width folded, punctuation and underscores as spaces."""
    folded = unicodedata.normalize("NFKC", name).casefold().replace("_", " ")
    return " ".join(re.sub(r"[^\w]+", " ", folded).split())


@dataclass(frozen=True)
class Entry:
    """One seed as read: its document and the SHA-256 of its canonical JSON."""

    doc: Mapping[str, Any]
    sha256: str

    @property
    def id(self) -> str:
        return str(self.doc["id"])

    @property
    def api(self) -> Mapping[str, Any]:
        return self.doc["channels"]["api"]  # type: ignore[no-any-return]

    @property
    def coverage(self) -> str:
        return str(self.api["coverage"])

    @property
    def connector(self) -> str | None:
        found = self.api.get("connector")
        return str(found) if found else None

    @property
    def verified_at(self) -> date | None:
        found = self.doc.get("verified_at")
        return date.fromisoformat(found) if found else None

    @property
    def verified(self) -> bool:
        return self.doc.get("verified_source") is not None

    def names(self) -> list[str]:
        """The names a search compares: the display name, the ID in words, the aliases."""
        found = [self.doc["display_name"], self.id, *self.doc.get("aliases", [])]
        return list(dict.fromkeys(n for n in (normalise(x) for x in found) if n))

    def words(self) -> str:
        """What the text search reads: the names, the categories and the objects the API reaches."""
        return " ".join(
            [
                *self.names(),
                *self.doc["categories"],
                *(o.replace("_", " ") for o in self.api.get("objects", [])),
            ]
        )


def catalog_dir() -> Path:
    return Path(os.environ.get(CATALOG_DIR_ENV) or "catalog")


def _plain(value: Any) -> Any:
    """YAML as JSON would have it: a date written bare (``2026-12-20``) as its ISO text."""
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_plain(v) for v in value]
    return value


def canonical(doc: Mapping[str, Any]) -> bytes:
    return json.dumps(doc, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def read(directory: Path) -> list[Entry]:
    """Every seed under ``directory/seed``, checked; ``CatalogError`` lists every problem at once."""
    validator = Draft202012Validator(json.loads((directory / SCHEMA_FILE).read_text(encoding="utf-8")))
    problems: list[str] = []
    entries: list[Entry] = []
    for path in sorted((directory / SEED_DIR).iterdir()):
        if path.suffix != ".yaml" or not path.is_file():
            problems.append(f"{path.name}: a seed is a .yaml file")
            continue
        try:
            doc = _plain(yaml.safe_load(path.read_text(encoding="utf-8")))
        except yaml.YAMLError as exc:
            problems.append(f"{path.name}: not YAML ({type(exc).__name__})")
            continue
        errors = sorted(validator.iter_errors(doc), key=lambda e: [str(p) for p in e.absolute_path])
        if errors:
            problems += [
                f"{path.name}: /{'/'.join(str(p) for p in e.absolute_path)}: {e.message}" for e in errors
            ]
            continue
        if doc["id"] != path.stem:
            problems.append(f"{path.name}: /id: is {doc['id']!r}, not the file's name")
            continue
        entries.append(Entry(doc, hashlib.sha256(canonical(doc)).hexdigest()))
    owner: dict[str, str] = {}
    for entry in entries:
        for name in entry.names():
            if owner.setdefault(name, entry.id) != entry.id:
                problems.append(f"{entry.id}.yaml: the name {name!r} is also {owner[name]}'s")
    if problems:
        raise CatalogError(problems)
    return entries


# ----------------------------------------------------------------------------------------------------- the load

UPSERT: Final = """
INSERT INTO connector_catalog AS c (id, display_name, categories, deployment, coverage, connector_id, names, spec,
                                    seed_sha256, verified_source, verified_at, search, in_release, loaded_at)
VALUES ($1, $2, $3, $4, $5, $6, $7, $8::jsonb, $9, $10, $11, to_tsvector('simple', $12), true, now())
ON CONFLICT (id) DO UPDATE SET
    display_name = EXCLUDED.display_name, categories = EXCLUDED.categories, deployment = EXCLUDED.deployment,
    coverage = EXCLUDED.coverage, connector_id = EXCLUDED.connector_id, names = EXCLUDED.names, spec = EXCLUDED.spec,
    seed_sha256 = EXCLUDED.seed_sha256, verified_source = EXCLUDED.verified_source,
    verified_at = EXCLUDED.verified_at, search = EXCLUDED.search, in_release = true, loaded_at = now()
"""


@dataclass(frozen=True)
class Loaded:
    added: int
    changed: int
    unchanged: int
    retired: int


async def load(conn: Any, entries: Sequence[Entry], *, retire_absent: bool) -> Loaded:
    """``entries`` written into ``connector_catalog`` in one transaction, in platform scope, on an asyncpg
    connection (the owner's at deploy). With ``retire_absent``, every other entry leaves the release."""
    added = changed = unchanged = retired = 0
    async with conn.transaction():
        await conn.execute("SELECT set_config('app.scope', 'platform', true)")
        before = {
            r["id"]: (r["seed_sha256"], r["in_release"])
            for r in await conn.fetch("SELECT id, seed_sha256, in_release FROM connector_catalog")
        }
        for entry in entries:
            was = before.get(entry.id)
            if was == (entry.sha256, True):
                unchanged += 1
                continue
            d = entry.doc
            await conn.execute(
                UPSERT,
                entry.id,
                d["display_name"],
                list(d["categories"]),
                d["deployment"],
                entry.coverage,
                entry.connector,
                entry.names(),
                canonical(d).decode(),
                entry.sha256,
                d.get("verified_source"),
                entry.verified_at,
                entry.words(),
            )
            if was is None:
                added += 1
            else:
                changed += 1
        if retire_absent:
            gone = await conn.fetch(
                "UPDATE connector_catalog SET in_release = false, loaded_at = now() "
                "WHERE in_release AND NOT (id = ANY($1::text[])) RETURNING id",
                [e.id for e in entries],
            )
            retired = len(gone)
    return Loaded(added, changed, unchanged, retired)


# ----------------------------------------------------------------------------------------------------- the API

# What this deployment ships for an entry ``c``: the connector of its API, and that of the engine it keeps its data in,
# which has the engine's ID (ADR-0154).
SHIPS: Final = (
    "EXISTS (SELECT 1 FROM connector_version v WHERE v.connector_id = c.connector_id "
    "AND v.status = 'active') AS shipped, "
    "EXISTS (SELECT 1 FROM connector_version v WHERE v.connector_id = c.spec #>> '{channels,database,engine}' "
    "AND v.status = 'active' AND (v.spec -> 'database') IS NOT NULL) AS database_shipped"
)
# The Bridge's adapters S-07 makes sources of (ADR-0164, ADR-0168, ADR-0178, ADR-0180); others the seeds name wait.
BRIDGE_ADAPTERS: Final = frozenset({"tally", "files", "sql", "odbc"})
# Those the agent's `sql` speaks to (ADR-0177, ADR-0184, ADR-0187, ADR-0188)
BRIDGE_ENGINES: Final = frozenset({"postgres", "mysql", "mariadb", "oracle", "mssql"})
# How the Bridge reads an engine on its own machine (Phase 5 plan D10): `sql` speaks to these itself, `odbc` goes
# through the driver installed there, and a database that is one file is a file. An engine not here has no adapter.
ADAPTER_OF: Final[Mapping[str, str]] = {
    "mssql": "sql",
    "mysql": "sql",
    "mariadb": "sql",
    "postgres": "sql",
    "oracle": "sql",
    "db2_ibm_i": "odbc",
    "firebird": "odbc",
    "informix": "odbc",
    "sybase_ase": "odbc",
    "sqlite": "files",
}


def engine_of(spec: Mapping[str, Any]) -> str | None:
    engine: str | None = (spec["channels"].get("database") or {}).get("engine")
    return engine


def adapter_of(spec: Mapping[str, Any]) -> str | None:
    """The Bridge adapter that reads the system where it runs: its own, else its engine's."""
    adapter: str | None = (spec["channels"].get("bridge") or {}).get("adapter")
    return adapter or ADAPTER_OF.get(engine_of(spec) or "")


def bridge_reads(adapter: str | None, engine: str | None, engine_shipped: bool) -> bool:
    """Whether S-07 can make a source of what this adapter reads: a database also needs its engine's connector here,
    whose spec says how its tables become streams."""
    if adapter == "sql":
        return engine in BRIDGE_ENGINES and engine_shipped
    return adapter in BRIDGE_ADAPTERS


_FIELDS: Final = (
    "c.id, c.display_name, c.categories, c.deployment, c.coverage, c.connector_id, c.spec, c.verified_source, "
    f"c.verified_at, {SHIPS}"
)
_OFFERED: Final = (
    "c.in_release AND c.enabled AND (CAST(:category AS text) IS NULL OR :category = ANY(c.categories))"
)
BROWSE: Final = text(
    f"SELECT {_FIELDS} FROM connector_catalog c WHERE {_OFFERED} ORDER BY c.display_name LIMIT :n"
)
SEARCH: Final = text(
    f"""
    SELECT * FROM (
        SELECT {_FIELDS},
               greatest(
                   coalesce(
                       (SELECT max(greatest(similarity(n, :q), word_similarity(:q, n)))
                        FROM unnest(c.names || c.operator_aliases) n),
                       0
                   ),
                   ts_rank(c.search, plainto_tsquery('simple', :q))
               ) AS score,
               c.search @@ plainto_tsquery('simple', :q) AS said
        FROM connector_catalog c WHERE {_OFFERED}
    ) m
    WHERE m.score >= :floor OR m.said
    ORDER BY m.score DESC, m.display_name
    LIMIT :n
    """
)
ONE: Final = text(
    f"SELECT {_FIELDS} FROM connector_catalog c WHERE c.id = :id AND c.in_release AND c.enabled"
)


def summary(row: Any) -> CatalogEntrySummaryOut:
    adapter, engine = adapter_of(row.spec), engine_of(row.spec)
    return CatalogEntrySummaryOut(
        id=row.id,
        display_name=row.display_name,
        categories=list(row.categories),
        deployment=row.deployment,
        coverage=row.coverage,
        connector=row.connector_id if row.shipped else None,
        database=engine if row.database_shipped else None,
        bridge=adapter if bridge_reads(adapter, engine, row.database_shipped) else None,
        verified=row.verified_source is not None,
    )


def detail(row: Any) -> CatalogEntryOut:
    spec: Mapping[str, Any] = row.spec
    channels: Mapping[str, Any] = spec["channels"]
    api: Mapping[str, Any] = channels["api"]
    file: Mapping[str, Any] | None = channels.get("file")
    return CatalogEntryOut(
        **summary(row).model_dump(),
        vendor_url=spec["vendor_url"],
        aliases=list(spec.get("aliases", [])),
        regions=list(spec.get("regions_common", [])),
        channels=[c for c in CHANNELS if c in channels],
        api=CatalogApiOut(
            auth=list(api.get("auth", [])),
            objects=list(api.get("objects", [])),
            gaps=list(api.get("gaps", [])),
            rate_limits=api.get("rate_limits"),
            plan_requirements=api.get("plan_requirements"),
            incremental=api.get("incremental"),
            webhooks=api.get("webhooks"),
        ),
        file=None
        if file is None
        else CatalogFileOut(export_guide=file.get("export_guide"), formats=list(file.get("formats", []))),
        browser_recipe=(channels.get("browser") or {}).get("recipe"),
        bridge_adapter=(channels.get("bridge") or {}).get("adapter"),
        database_engine=engine_of(spec),
        cbm_template=spec.get("cbm_template"),
        verified_source=row.verified_source,
        verified_at=row.verified_at,
        notes=spec.get("notes", ""),
    )


async def search(
    state: AppState, org_id: uuid.UUID, user_id: uuid.UUID, q: str, category: str | None, limit: int
) -> list[CatalogEntrySummaryOut]:
    """The entries offered, by name when nothing was typed, else by how well they match ``q``."""
    words = normalise(q)
    async with state.db.org_tx(org_id, user_id) as session:
        if not words:
            rows = (await session.execute(BROWSE, {"category": category, "n": limit})).all()
        else:
            params = {"q": words, "category": category, "n": limit, "floor": MATCH_FLOOR}
            rows = (await session.execute(SEARCH, params)).all()
    return [summary(r) for r in rows]


async def get(state: AppState, org_id: uuid.UUID, user_id: uuid.UUID, catalog_id: str) -> CatalogEntryOut:
    async with state.db.org_tx(org_id, user_id) as session:
        row = (await session.execute(ONE, {"id": catalog_id})).one_or_none()
    if row is None:
        raise not_found()
    return detail(row)


# ------------------------------------------------------------------------------------------- the coverage doc


def _cell(value: str) -> str:
    return value.replace("|", "\\|")


def render_coverage(entries: Sequence[Entry]) -> str:
    """``docs/research/connector_coverage.md``: every seed, its API coverage and the evidence for it."""
    ordered = sorted(entries, key=lambda e: (normalise(e.doc["display_name"]), e.id))
    verified = Counter(e.coverage for e in entries if e.verified)
    hypotheses = Counter(e.coverage for e in entries if not e.verified)
    lines = [
        "# Connector coverage",
        "",
        "Generated from `catalog/seed/` by `scripts/catalog_coverage.py` (ADR-0128); do not edit it by hand. An entry",
        "without evidence (`verified_source`, `verified_at`) is a hypothesis and does not count as researched",
        "(Phase 4 plan D11).",
        "",
        f"{len(entries)} systems: {sum(verified.values())} verified, {sum(hypotheses.values())} hypotheses; "
        f"{sum(1 for e in entries if e.connector)} with a DCS connector.",
        "",
        "| API coverage | Verified | Hypotheses |",
        "|---|---|---|",
        *(f"| {c} | {verified[c]} | {hypotheses[c]} |" for c in COVERAGES),
        "",
        "| System | Categories | Deployment | API coverage | DCS connector | Auth | Webhooks | Evidence |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for e in ordered:
        api = e.api
        webhooks = api.get("webhooks")
        hooks = "unknown" if webhooks is None else ("yes" if webhooks else "no")
        evidence = f"[{e.doc['verified_at']}]({e.doc['verified_source']})" if e.verified else "hypothesis"
        lines.append(
            f"| {_cell(e.doc['display_name'])} (`{e.id}`) | {', '.join(e.doc['categories'])} | "
            f"{e.doc['deployment']} | {e.coverage} | {f'`{e.connector}`' if e.connector else 'none'} | "
            f"{', '.join(api.get('auth', [])) or 'unknown'} | {hooks} | {evidence} |"
        )
    return "\n".join(lines) + "\n"

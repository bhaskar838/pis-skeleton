"""The Data Readiness Profile v1: what data the tenant has, how complete and how far back (SPEC §6.11; ADR-0070).

``build`` reads the tenant's core and writes one document per ``contracts/drp.v1.json``. ``snapshot`` builds it, checks
it against the contract, and keeps it in ``drp.snapshot`` when what it says changed (its ``content_hash`` leaves out
``generated_at`` and the freshness, which change with the clock). The transform worker takes one after every load and
replay; the data-api serves the latest (``GET /v1/drp``).

Per entity (rows that are not deleted: a dimension's current versions, a fact's records):

* ``rows``, and ``parties``: distinct ``party_id`` values (the rows themselves for ``party``).
* ``history``: the span of ``history_field`` (its first required date or timestamp field, else its first commonly
  needed one; timestamps in UTC), the calendar months it covers and how many of them have no row.
* ``completeness``: for each commonly needed field (CBM ``needed``), the share of rows with a value. A secret field
  counts its ``_hmac`` column.
* ``base_amounts``: entities with amounts, the share of rows with a base amount (plan D12).
* ``dq_score`` (null until P7's rules), ``freshness_hours`` (since the newest batch that wrote the rows was
  extracted) and ``sources``.

Domain readiness and the business signals follow the rules the contract states. Everything is a count, a share, a
date, a code or a source ID: no personal value leaves core this way, pseudonymised employees included.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any, Final

import asyncpg

from dcs_cbm.entities import CBM
from dcs_cbm.migrate import CBM_VERSION
from dcs_cbm.model import Cbm, Domain, EntityDef, FieldType, qi
from dcs_contracts.drp import DRP_VERSION, validate_drp

LOCK: Final = "drp:snapshot"
NO_TPS: Final = "0.0.0"
READY_COMPLETENESS: Final = 0.8  # part of what READY means in DRP v1: a new rule is a new DRP version
MAX_CHANNELS: Final = 10
SUBSCRIPTION = ("membership", "subscription")
TRANSACTIONAL = ("order", "invoice", "payment")
PROJECT = ("quote",)
DATES = (FieldType.DATE, FieldType.TIMESTAMP)


def history_field(entity: EntityDef) -> str | None:
    """The field an entity's history is read from: its first required date or timestamp, else its first needed one."""
    dated = [f for f in entity.fields if f.spec.type in DATES]
    for chosen in ([f for f in dated if f.spec.required], [f for f in dated if f.spec.needed]):
        if chosen:
            return chosen[0].name
    return None


def needed_columns(entity: EntityDef) -> dict[str, str]:
    """Each commonly needed field, with the core column that says whether a row has it."""
    return {
        f.name: f"{f.name}_hmac" if f.spec.type is FieldType.SECRET else f.name
        for f in entity.fields
        if f.spec.needed
    }


def months_between(first: date, last: date) -> int:
    """Calendar months from ``first`` to ``last``, both counted."""
    return (last.year - first.year) * 12 + last.month - first.month + 1


def _alive(entity: EntityDef) -> str:
    return "is_current AND NOT is_deleted" if entity.is_dimension else "NOT is_deleted"


def _names(entity: EntityDef) -> set[str]:
    return {c.name for c in entity.columns}


async def _entity(conn: asyncpg.Connection, entity: EntityDef, generated_at: datetime) -> dict[str, Any]:
    table, alive, names = f"core.{qi(entity.table)}", _alive(entity), _names(entity)
    needed = needed_columns(entity)
    picks = ["count(*) AS rows"]
    if "party_id" in names:
        picks.append("count(DISTINCT party_id) AS parties")
    hf = history_field(entity)
    if hf is not None:
        day = (
            f"CAST({qi(hf)} AT TIME ZONE 'UTC' AS date)"
            if entity.field(hf).spec.type is FieldType.TIMESTAMP
            else qi(hf)
        )
        picks += [
            f"min({day}) AS first",
            f"max({day}) AS last",
            f"count(DISTINCT date_trunc('month', {day})) AS lived",
        ]
    picks += [f"count({qi(column)}) AS {qi('n_' + name)}" for name, column in needed.items()]
    if "fx_rate_to_base" in names:
        picks.append("count(fx_rate_to_base) AS based")
    picks.append("avg(dq_score) AS dq")
    row = await conn.fetchrow(f"SELECT {', '.join(picks)} FROM {table} WHERE {alive}")
    if row is None or row["rows"] == 0:
        return {"present": False}
    rows: int = row["rows"]
    out: dict[str, Any] = {"present": True, "rows": rows}
    if entity.table == "party":
        out["parties"] = rows
    elif "party_id" in names:
        out["parties"] = row["parties"]
    out["history"] = None
    if hf is not None and row["first"] is not None:
        months = months_between(row["first"], row["last"])
        out["history"] = {
            "field": hf,
            "first": row["first"].isoformat(),
            "last": row["last"].isoformat(),
            "months": months,
            "gap_months": months - row["lived"],
        }
    out["completeness"] = {name: round(row["n_" + name] / rows, 4) for name in needed}
    if "fx_rate_to_base" in names:
        out["base_amounts"] = round(row["based"] / rows, 4)
    out["dq_score"] = None if row["dq"] is None else round(float(row["dq"]), 4)
    newest = await conn.fetchval(
        "SELECT max(b.extracted_at) FROM raw_registry.ingestion_batch b "
        f"WHERE b.id IN (SELECT batch_id FROM {table} WHERE {alive})"
    )
    out["freshness_hours"] = (
        None if newest is None else round(max((generated_at - newest).total_seconds(), 0) / 3600, 1)
    )
    sources = await conn.fetch(
        f"SELECT DISTINCT s->>'source_id' AS source FROM {table}, jsonb_array_elements(source_refs) s "
        f"WHERE {alive} AND s->>'source_id' IS NOT NULL ORDER BY 1"
    )
    out["sources"] = [s["source"] for s in sources]
    return out


def readiness(cbm: Cbm, entities: dict[str, dict[str, Any]]) -> dict[str, str]:
    """Each domain as a whole, by the contract's rule."""
    out: dict[str, str] = {}
    for domain in Domain:
        members = [e for e in cbm.entities if e.meta.domain is domain]
        present = [e for e in members if entities[e.table]["present"]]
        if not present:
            out[domain.value] = "MISSING"
            continue
        facts = [e for e in members if not e.is_dimension]
        has_fact = not facts or any(entities[e.table]["present"] for e in facts)
        complete = all(_mean(entities[e.table]["completeness"]) >= READY_COMPLETENESS for e in present)
        out[domain.value] = "READY" if has_fact and complete else "PARTIAL"
    return out


def _mean(completeness: dict[str, float]) -> float:
    return sum(completeness.values()) / len(completeness) if completeness else 1.0


async def _signals(conn: asyncpg.Connection, cbm: Cbm, entities: dict[str, dict[str, Any]]) -> dict[str, Any]:
    def has(names: tuple[str, ...]) -> bool:
        return any(entities.get(n, {}).get("present") for n in names)

    model = [
        name
        for name, tables in (
            ("subscription", SUBSCRIPTION),
            ("transactional", TRANSACTIONAL),
            ("project", PROJECT),
        )
        if has(tables)
    ]
    b2c_ratio = None
    if has(("party",)):
        b2b, b2c = await conn.fetchrow(
            "SELECT count(*) FILTER (WHERE type = 'b2b'), count(*) FILTER (WHERE type = 'b2c') FROM core.party "
            "WHERE is_current AND NOT is_deleted"
        ) or (0, 0)
        b2c_ratio = round(b2c / (b2b + b2c), 4) if b2b + b2c else None
    locations = entities["location"].get("rows", 0) if "location" in entities else 0
    currencies: set[str] = set()
    for e in cbm.entities:
        if entities[e.table]["present"] and "currency" in _names(e):
            found = await conn.fetch(
                f"SELECT DISTINCT currency FROM core.{qi(e.table)} WHERE {_alive(e)} AND currency IS NOT NULL"
            )
            currencies.update(r["currency"] for r in found)
    channels: list[str] = []
    if has(("order",)):
        found = await conn.fetch(
            'SELECT lower(trim(channel)) AS channel, count(*) AS n FROM core."order" WHERE NOT is_deleted '
            "AND nullif(trim(channel), '') IS NOT NULL GROUP BY 1 ORDER BY n DESC, 1 LIMIT $1",
            MAX_CHANNELS,
        )
        channels = [r["channel"][:64] for r in found]
    return {
        "revenue_model": model,
        "b2c_ratio": b2c_ratio,
        "locations": locations,
        "currencies": sorted(c for c in currencies if len(c) == 3 and c.isascii() and c.isupper()),
        "channels": list(dict.fromkeys(channels)),
    }


async def build(
    conn: asyncpg.Connection,
    tenant_id: str,
    *,
    generated_at: datetime | None = None,
    cbm: Cbm = CBM,
    cbm_version: str = CBM_VERSION,
) -> dict[str, Any]:
    """The tenant's DRP as of now (or ``generated_at``), read from core in one snapshot of the database."""
    now = generated_at or datetime.now(UTC)
    async with conn.transaction(isolation="repeatable_read", readonly=True):
        tps = await conn.fetchval("SELECT version FROM mapping.tps_version WHERE is_current")
        entities = {e.table: await _entity(conn, e, now) for e in cbm.entities}
        signals = await _signals(conn, cbm, entities)
    return {
        "drp_version": DRP_VERSION,
        "tenant_id": tenant_id,
        "generated_at": now.isoformat().replace("+00:00", "Z"),
        "tps_version": tps or NO_TPS,
        "cbm_version": cbm_version,
        "business_signals": signals,
        "entities": entities,
        "domains": readiness(cbm, entities),
    }


def content_hash(doc: dict[str, Any]) -> str:
    """What the document says, leaving out what changes with the clock (``generated_at``, each freshness)."""
    steady = {k: v for k, v in doc.items() if k != "generated_at"}
    steady["entities"] = {
        name: {k: v for k, v in e.items() if k != "freshness_hours"} for name, e in doc["entities"].items()
    }
    text = json.dumps(steady, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class Snapshot:
    drp: dict[str, Any]
    content_hash: str
    written: bool  # False: the latest snapshot already said the same


async def snapshot(
    conn: asyncpg.Connection, tenant_id: str, *, generated_at: datetime | None = None
) -> Snapshot:
    """Build the DRP, check it against the contract, and keep it when it says something new."""
    doc = await build(conn, tenant_id, generated_at=generated_at)
    validate_drp(doc)
    digest = content_hash(doc)
    async with conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", LOCK)
        latest = await conn.fetchval(
            "SELECT content_hash FROM drp.snapshot ORDER BY generated_at DESC, id LIMIT 1"
        )
        if latest == digest:
            return Snapshot(doc, digest, written=False)
        await conn.execute(
            "INSERT INTO drp.snapshot (generated_at, drp_version, tps_version, cbm_version, content_hash, drp) "
            "VALUES ($1, $2, $3, $4, $5, $6::jsonb)",
            datetime.fromisoformat(doc["generated_at"]),
            doc["drp_version"],
            doc["tps_version"],
            doc["cbm_version"],
            digest,
            json.dumps(doc, sort_keys=True),
        )
    return Snapshot(doc, digest, written=True)

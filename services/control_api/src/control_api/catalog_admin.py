"""M-04, the connector registry (SPEC §9.3; P4-T2b, ADR-0132): the catalog as DCS staff see and run it.

* **Entries** (``list_entries``, ``get_entry``): every entry the catalog holds, in the release or not, enabled or not,
  with the seed's research data and evidence, the versions of the connector it names (``connector_version``), the
  active version's rate, and the connector's health: the last seven days of its API syncs across every organisation,
  as counts and reason codes (no organisation, source or record is named).
* **The operator's values** (``change``): ``enabled``, aliases, notes and a lower rate (plan D11). The seed's
  research data is never changed here: that is a pull request with its evidence. An alias is kept as a search compares
  names (``catalog.normalise``), never one a seed already gives; the rate must be lower than the active version's,
  which ``Rate.of`` would ignore otherwise. Every change is audited (``catalog.entry_changed``) with what changed:
  counts for aliases, never the notes' words.
* **Candidates** (``list_candidates``, ``triage``): the names organisations typed that the catalog did not know, once
  per name as a search compares it, with how many organisations typed it. Triage acts on every organisation's row of
  that name: ``merge`` adds it to an entry's aliases (so the next owner who types it gets the entry) and marks the
  rows merged with that entry; ``research`` and ``reject`` mark them. Audited as ``catalog.candidate_triaged`` with
  the action, the entry and the number of rows, never the name (ADR-0129: names are never logged or audited).
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Final

from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from control_api import audit
from control_api.catalog import normalise
from control_api.deps import StaffContext
from control_api.models import CatalogCandidate, CatalogEntry, ConnectorVersion
from control_api.schemas import (
    CandidateTriageIn,
    CatalogAdminEntryOut,
    CatalogCandidateOut,
    CatalogEntryPatchIn,
    ConnectorHealthOut,
    ConnectorVersionOut,
)
from control_api.state import AppState
from dcs_common.problem import ProblemError

ENTRY_CHANGED: Final = "catalog.entry_changed"
CANDIDATE_TRIAGED: Final = "catalog.candidate_triaged"
HEALTH_DAYS: Final = 7
FINISHED: Final = ("succeeded", "partial", "failed")

HEALTH: Final = text(
    """
    SELECT s.catalog_id AS connector, r.status, coalesce(r.error->>'code', '') AS code, count(*) AS n,
           max(r.finished_at) AS last
    FROM sync_run r JOIN source s ON s.id = r.source_id
    WHERE s.channel IN ('api', 'database') AND r.status = ANY(:finished) AND r.created_at >= :since
      AND (CAST(:connector AS text) IS NULL OR s.catalog_id = :connector)
    GROUP BY 1, 2, 3
    """
)


def _not_found() -> ProblemError:
    return ProblemError(404, slug="not-found", detail="No catalog entry has this ID.")


def _health(rows: Sequence[Any]) -> dict[str, ConnectorHealthOut]:
    by: dict[str, dict[str, Any]] = {}
    for row in rows:
        h = by.setdefault(
            row.connector, {"succeeded": 0, "partial": 0, "failed": 0, "reasons": {}, "last": None}
        )
        h[row.status] += row.n
        if row.status != "succeeded" and row.code:
            h["reasons"][row.code] = h["reasons"].get(row.code, 0) + row.n
        if row.last is not None and (h["last"] is None or row.last > h["last"]):
            h["last"] = row.last
    out = {}
    for connector, h in by.items():
        runs = h["succeeded"] + h["partial"] + h["failed"]
        out[connector] = ConnectorHealthOut(
            runs=runs,
            succeeded=h["succeeded"],
            partial=h["partial"],
            failed=h["failed"],
            error_rate=round((h["partial"] + h["failed"]) / runs, 4) if runs else 0.0,
            reasons=dict(sorted(h["reasons"].items(), key=lambda kv: (-kv[1], kv[0]))),
            last_run_at=h["last"],
        )
    return out


def _empty() -> ConnectorHealthOut:
    return ConnectorHealthOut(
        runs=0, succeeded=0, partial=0, failed=0, error_rate=0.0, reasons={}, last_run_at=None
    )


def connector_of(entry: CatalogEntry) -> str | None:
    """The connector that reads the system: the API connector its seed names, or a database engine's own (ADR-0154),
    which has the engine's ID. A system that only keeps its data in an engine is not that engine."""
    engine = (entry.spec["channels"].get("database") or {}).get("engine")
    return entry.connector_id or (entry.id if engine == entry.id else None)


def _spec_rate(versions: Sequence[ConnectorVersion]) -> float | None:
    """None for a database: it is read a table at a time, never by a rate."""
    active = [v for v in versions if v.status == "active"]
    if not active:
        return None
    newest = max(active, key=lambda v: v.released_at)
    if "database" in newest.spec:
        return None
    rate = (newest.spec.get("rate_limit") or {}).get("default_rps")
    return float(rate) if isinstance(rate, int | float) else None


def _out(
    entry: CatalogEntry, versions: Sequence[ConnectorVersion], health: dict[str, ConnectorHealthOut]
) -> CatalogAdminEntryOut:
    connector = connector_of(entry)
    return CatalogAdminEntryOut(
        id=entry.id,
        display_name=entry.display_name,
        categories=list(entry.categories),
        deployment=entry.deployment,
        coverage=entry.coverage,  # type: ignore[arg-type]
        connector=connector,
        versions=[
            ConnectorVersionOut(version=v.version, status=v.status, released_at=v.released_at)  # type: ignore[arg-type]
            for v in sorted(versions, key=lambda v: v.released_at, reverse=True)
        ],
        spec_rate_per_second=_spec_rate(versions),
        verified_source=entry.verified_source,
        verified_at=entry.verified_at,
        in_release=entry.in_release,
        enabled=entry.enabled,
        operator_aliases=list(entry.operator_aliases),
        operator_notes=entry.operator_notes,
        rate_per_second=float(entry.rate_per_second) if entry.rate_per_second is not None else None,
        operator_updated_at=entry.operator_updated_at,
        health=(health.get(connector) or _empty()) if connector else None,
    )


async def _read(s: AsyncSession, catalog_id: str | None) -> list[CatalogAdminEntryOut]:
    stmt = select(CatalogEntry).order_by(CatalogEntry.display_name)
    if catalog_id is not None:
        stmt = stmt.where(CatalogEntry.id == catalog_id)
    entries = list((await s.execute(stmt)).scalars())
    connectors = sorted({c for c in map(connector_of, entries) if c})
    versions: dict[str, list[ConnectorVersion]] = {}
    health: dict[str, ConnectorHealthOut] = {}
    if connectors:
        for v in (
            await s.execute(select(ConnectorVersion).where(ConnectorVersion.connector_id.in_(connectors)))
        ).scalars():
            versions.setdefault(v.connector_id, []).append(v)
        since = datetime.now(UTC) - timedelta(days=HEALTH_DAYS)
        only = connectors[0] if catalog_id is not None else None
        rows = (
            await s.execute(HEALTH, {"finished": list(FINISHED), "since": since, "connector": only})
        ).all()
        health = _health(rows)
    return [_out(e, versions.get(connector_of(e) or "", []), health) for e in entries]


async def list_entries(state: AppState) -> list[CatalogAdminEntryOut]:
    async with state.db.platform_tx() as s:
        return await _read(s, None)


async def get_entry(state: AppState, catalog_id: str) -> CatalogAdminEntryOut:
    async with state.db.platform_tx() as s:
        found = await _read(s, catalog_id)
    if not found:
        raise _not_found()
    return found[0]


def _aliases(entry: CatalogEntry, given: Sequence[str]) -> list[str]:
    """Names as a search compares them, once each, none a seed already gives; refused when one is empty."""
    seeded = set(entry_names(entry))
    out: list[str] = []
    for name in given:
        key = normalise(name)
        if not key:
            raise ProblemError(422, slug="alias-invalid", detail="An alias needs letters or digits.")
        if key not in seeded and key not in out:
            out.append(key)
    return out


def entry_names(entry: CatalogEntry) -> list[str]:
    """The names the seed gives an entry, as a search compares them."""
    spec = entry.spec
    found = (normalise(n) for n in (spec.get("display_name", ""), entry.id, *spec.get("aliases", [])))
    return list(dict.fromkeys(n for n in found if n))


async def change(
    state: AppState, ctx: StaffContext, catalog_id: str, body: CatalogEntryPatchIn
) -> CatalogAdminEntryOut:
    given = body.model_dump(exclude_unset=True)
    if not given:
        raise ProblemError(422, slug="nothing-to-change", detail="Name at least one value to change.")
    async with state.db.platform_tx() as s:
        entry = await s.get(CatalogEntry, catalog_id, with_for_update=True)
        if entry is None:
            raise _not_found()
        values: dict[str, Any] = {}
        details: dict[str, Any] = {}
        if "enabled" in given and body.enabled is not None and body.enabled != entry.enabled:
            values["enabled"] = details["enabled"] = body.enabled
        if "operator_aliases" in given:
            aliases = _aliases(entry, body.operator_aliases or [])
            if aliases != list(entry.operator_aliases):
                values["operator_aliases"] = aliases
                details["aliases"] = len(aliases)
        if "operator_notes" in given:
            notes = (body.operator_notes or "").strip() or None
            if notes != entry.operator_notes:
                values["operator_notes"] = notes
                details["notes"] = "set" if notes else "cleared"
        if "rate_per_second" in given:
            rate = body.rate_per_second
            if rate is not None:
                versions = (
                    await s.execute(
                        select(ConnectorVersion).where(ConnectorVersion.connector_id == entry.connector_id)
                    )
                ).scalars()
                spec_rate = _spec_rate(list(versions)) if entry.connector_id else None
                if spec_rate is None:
                    raise ProblemError(
                        409,
                        slug="no-connector",
                        detail="Only an entry whose connector ships has a rate to lower.",
                    )
                if rate >= spec_rate:
                    raise ProblemError(
                        422,
                        slug="rate-not-lower",
                        detail=f"The override must be lower than the connector's {spec_rate:g} a second.",
                    )
            now_rate = Decimal(str(rate)) if rate is not None else None
            if now_rate != entry.rate_per_second:
                values["rate_per_second"] = now_rate
                details["rate_per_second"] = rate
        if values:
            values_with_time = {**values}
            if set(values) - {"enabled"}:
                values_with_time["operator_updated_at"] = func.now()
            await s.execute(
                update(CatalogEntry).where(CatalogEntry.id == catalog_id).values(**values_with_time)
            )
            await audit.emit(
                s,
                actor=ctx.actor,
                action=ENTRY_CHANGED,
                org_id=None,
                target_type="catalog_entry",
                target_id=catalog_id,
                details={"changed": sorted(details), **details},
            )
        found = await _read(s, catalog_id)
    return found[0]


CANDIDATES: Final = text(
    """
    SELECT c.name_key, (array_agg(c.raw_name ORDER BY c.created_at))[1] AS raw_name,
           count(DISTINCT c.org_id) AS organisations,
           CASE WHEN bool_or(c.status = 'new') THEN 'new' ELSE min(c.status) END AS status,
           (array_agg(c.normalized_guess ORDER BY c.updated_at DESC)
               FILTER (WHERE c.normalized_guess IS NOT NULL))[1] AS guess,
           min(c.created_at) AS first_seen, max(c.updated_at) AS last_seen
    FROM catalog_candidate c
    GROUP BY c.name_key
    HAVING CAST(:status AS text) IS NULL OR bool_or(c.status = :status)
    ORDER BY count(DISTINCT c.org_id) DESC, max(c.updated_at) DESC, c.name_key
    LIMIT :n
    """
)


async def list_candidates(state: AppState, status: str | None, limit: int) -> list[CatalogCandidateOut]:
    async with state.db.platform_tx() as s:
        rows = (await s.execute(CANDIDATES, {"status": status, "n": limit})).all()
    return [
        CatalogCandidateOut(
            name_key=r.name_key,
            raw_name=r.raw_name,
            organisations=r.organisations,
            status=r.status,
            guess=r.guess,
            first_seen=r.first_seen,
            last_seen=r.last_seen,
        )
        for r in rows
    ]


async def triage(state: AppState, ctx: StaffContext, body: CandidateTriageIn) -> int:
    """Marks every organisation's row of the name; ``merge`` also makes it the entry's alias. The rows changed."""
    key = normalise(body.name_key)
    if key != body.name_key:
        raise ProblemError(422, slug="name-key-invalid", detail="Name the candidate as the list shows it.")
    if body.action == "merge" and body.catalog_id is None:
        raise ProblemError(422, slug="entry-missing", detail="Merging needs the entry the name is.")
    async with state.db.platform_tx() as s:
        status = {"merge": "merged", "research": "researching", "reject": "rejected"}[body.action]
        values: dict[str, Any] = {"status": status, "updated_at": func.now()}
        if body.action == "merge":
            entry = await s.get(CatalogEntry, body.catalog_id, with_for_update=True)
            if entry is None:
                raise _not_found()
            if key not in entry_names(entry) and key not in entry.operator_aliases:
                if len(entry.operator_aliases) >= 20:
                    raise ProblemError(409, slug="aliases-full", detail="The entry has 20 aliases already.")
                await s.execute(
                    update(CatalogEntry)
                    .where(CatalogEntry.id == entry.id)
                    .values(operator_aliases=[*entry.operator_aliases, key], operator_updated_at=func.now())
                )
            values["normalized_guess"] = entry.id
        changed = (
            await s.execute(
                update(CatalogCandidate)
                .where(CatalogCandidate.name_key == key)
                .values(**values)
                .returning(CatalogCandidate.id)
            )
        ).all()
        if not changed:
            raise ProblemError(404, slug="not-found", detail="No organisation typed this name.")
        await audit.emit(
            s,
            actor=ctx.actor,
            action=CANDIDATE_TRIAGED,
            org_id=None,
            target_type="catalog_entry" if body.catalog_id else "catalog_candidate",
            target_id=body.catalog_id,
            details={"action": body.action, "rows": len(changed)},
        )
    return len(changed)

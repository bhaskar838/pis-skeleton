"""ref.data_health (SPEC §7.7): the data's quality and coverage, read from the run's DRP snapshot alone.

It reads no view: the Data Readiness Profile (ADR-0070) already holds what it shows, as counts and shares. A run
without a snapshot needs more data. The figures: entities with rows, their records, domains ready, and the average
share of commonly needed fields filled in; then a row per entity with rows, history, completeness, base amounts and
freshness. Names come from the CBM (entity and domain names), never from the tenant's rows.
"""

from __future__ import annotations

from collections.abc import Mapping
from statistics import fmean
from typing import Any

from dcs_tool_sdk import Context, InsufficientData, blocks, run

COLUMNS = [
    blocks.column("entity", "Data"),
    blocks.column("rows", "Records", "number"),
    blocks.column("months", "Months of history", "number"),
    blocks.column("completeness", "Fields filled in", "percent"),
    blocks.column("base_amounts", "Amounts in base currency", "percent"),
    blocks.column("freshness_hours", "Hours since the latest", "number"),
]


def completeness(profile: Mapping[str, Any]) -> float | None:
    """The mean share of the entity's commonly needed fields that rows fill in; None when it has none."""
    shares = [v for v in (profile.get("completeness") or {}).values() if isinstance(v, int | float)]
    return round(fmean(shares), 4) if shares else None


def present(drp: Mapping[str, Any]) -> list[tuple[str, Mapping[str, Any]]]:
    """The entities with rows, most rows first, then by name."""
    rows = [(name, p) for name, p in (drp.get("entities") or {}).items() if p.get("present") is True]
    return sorted(rows, key=lambda item: (-int(item[1].get("rows", 0)), item[0]))


def row(name: str, profile: Mapping[str, Any]) -> dict[str, Any]:
    history = profile.get("history")
    return {
        "entity": name.replace("_", " "),
        "rows": profile.get("rows"),
        "months": history.get("months") if isinstance(history, dict) else None,
        "completeness": completeness(profile),
        "base_amounts": profile.get("base_amounts"),
        "freshness_hours": profile.get("freshness_hours"),
    }


def figures(drp: Mapping[str, Any]) -> list[dict[str, Any]]:
    entities = present(drp)
    domains = drp.get("domains") or {}
    ready = sum(1 for status in domains.values() if status == "READY")
    shares = [s for _, p in entities if (s := completeness(p)) is not None]
    return [
        blocks.kpi_value(
            "Data with records", len(entities), "count", caption=f"of {len(drp.get('entities') or {})}"
        ),
        blocks.kpi_value("Records", sum(int(p.get("rows", 0)) for _, p in entities), "count"),
        blocks.kpi_value("Areas ready", ready, "count", caption=f"of {len(domains)}"),
        blocks.kpi_value("Fields filled in", round(fmean(shares), 4) if shares else None, "percent"),
    ]


@run
def main(ctx: Context) -> None:
    drp = ctx.drp
    if drp is None:
        raise InsufficientData("Needs a Data Readiness Profile: load a dataset first.")
    ctx.progress(30, "reading the readiness profile")
    entities = present(drp)
    shown = [
        blocks.kpi_group(figures(drp), title="Coverage"),
        blocks.table(COLUMNS, [row(name, p) for name, p in entities], title="By kind of data"),
    ]
    summary = (
        f"{len(entities)} kinds of data have records, as of the profile of {drp.get('generated_at', '?')}."
    )
    ctx.emit([blocks.insight("data_health", "Data health", shown, importance="low", summary=summary)])

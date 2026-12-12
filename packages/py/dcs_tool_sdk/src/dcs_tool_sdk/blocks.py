"""Builders for InsightResult parts (SPEC §7.6, ADR-0082): plain dicts in the contract's shape, an optional key left
out when it is not given. They only save typing the keys: ``ctx.emit`` checks the whole result.

    insight("revenue", "Revenue by month", [
        kpi("Total", 48230000, "INR_minor", delta=delta(0.12, "yoy")),
        timeseries({"Invoiced": [("2025-11", 3750000), ("2025-12", 3920000)]}, unit="INR_minor", interval="month"),
    ])

Money is in minor units of the org's currency (``INR_minor``: paise), as the CBM keeps it.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Literal

from dcs_contracts.insight_result import ActionProposal, Artifact, Insight

Block = dict[str, Any]
Number = int | float
Level = Literal["low", "medium", "high"]


def _given(**fields: Any) -> dict[str, Any]:
    return {key: value for key, value in fields.items() if value is not None}


def insight(
    id: str,
    title: str,
    blocks: Sequence[Block],
    *,
    importance: Literal["low", "medium", "high", "critical"] = "medium",
    summary: str | None = None,
    evidence: Sequence[Mapping[str, Any]] | None = None,
    confidence: float | None = None,
) -> Insight:
    doc: Insight = {"id": id, "title": title, "importance": importance, "blocks": list(blocks)}
    if summary is not None:
        doc["summary"] = summary
    if evidence is not None:
        doc["evidence"] = [dict(e) for e in evidence]
    if confidence is not None:
        doc["confidence"] = confidence
    return doc


def evidence(
    entity: str,
    *,
    ids: Sequence[str] | None = None,
    filter: Sequence[tuple[str, str, Any]] | None = None,
    label: str | None = None,
) -> dict[str, Any]:
    """The core records behind an insight: by ID, or by ``(field, op, value)`` filters on CBM fields."""
    rows = None if filter is None else [{"field": f, "op": op, "value": v} for f, op, v in filter]
    return _given(entity=entity, label=label, ids=None if ids is None else list(ids), filter=rows)


def delta(
    value: Number, period: Literal["dod", "wow", "mom", "qoq", "yoy", "period"], *, good: str | None = None
) -> dict[str, Any]:
    """A change against an earlier period as a share (0.12 for +12 %); ``good="down"`` when lower is better."""
    return _given(value=value, period=period, good=good)


def kpi_value(
    label: str,
    value: Number | None,
    unit: str,
    *,
    delta: Mapping[str, Any] | None = None,
    caption: str | None = None,
) -> dict[str, Any]:
    """One figure of a ``kpi_group`` or a segment; ``value`` None when it cannot be known."""
    figure: dict[str, Any] = {"label": label, "value": value, "unit": unit}
    return figure | _given(delta=None if delta is None else dict(delta), caption=caption)


def kpi(
    label: str,
    value: Number | None,
    unit: str,
    *,
    delta: Mapping[str, Any] | None = None,
    caption: str | None = None,
) -> Block:
    return {"type": "kpi", **kpi_value(label, value, unit, delta=delta, caption=caption)}


def kpi_group(items: Sequence[Mapping[str, Any]], *, title: str | None = None) -> Block:
    return _given(type="kpi_group", title=title, items=[dict(i) for i in items])


def timeseries(
    series: Mapping[str, Sequence[tuple[str, Number | None]]],
    *,
    unit: str,
    interval: Literal["day", "week", "month", "quarter", "year"],
    title: str | None = None,
) -> Block:
    """Series by name, each a list of ``(time, value)``: a month ``2025-12``, a day or a timestamp."""
    return _given(
        type="timeseries",
        title=title,
        unit=unit,
        interval=interval,
        series=[
            {"name": name, "points": [{"t": t, "v": v} for t, v in points]} for name, points in series.items()
        ],
    )


def column(
    key: str,
    label: str,
    kind: Literal["text", "number", "money", "percent", "date", "record"] = "text",
    *,
    unit: str | None = None,
    entity: str | None = None,
) -> dict[str, Any]:
    """A table column; a ``record`` column holds core IDs of ``entity`` and links to D-07."""
    return _given(key=key, label=label, kind=kind, unit=unit, entity=entity)


def table(
    columns: Sequence[Mapping[str, Any]], rows: Sequence[Mapping[str, Any]], *, title: str | None = None
) -> Block:
    return _given(type="table", title=title, columns=[dict(c) for c in columns], rows=[dict(r) for r in rows])


def chart(spec: Mapping[str, Any], *, title: str | None = None) -> Block:
    """A Vega-Lite 5 unit spec from the allowlisted subset: inline ``data.values`` only (ADR-0082)."""
    return _given(type="chart", title=title, spec=dict(spec))


def bar_chart(
    values: Sequence[Mapping[str, Any]],
    *,
    x: str,
    y: str,
    x_title: str | None = None,
    y_title: str | None = None,
    horizontal: bool = False,
    title: str | None = None,
) -> Block:
    """Bars of ``y`` (a number) per ``x`` (a category), largest first; ``horizontal`` puts the categories on y."""
    category = _given(field=x, type="nominal", sort="-y" if not horizontal else "-x", title=x_title)
    measure = _given(field=y, type="quantitative", title=y_title)
    encoding = {"y": category, "x": measure} if horizontal else {"x": category, "y": measure}
    spec = {
        "$schema": "vega-lite-v5",
        "mark": {"type": "bar", "tooltip": True},
        "data": {"values": list(values)},
    }
    return chart({**spec, "encoding": encoding}, title=title)


def segment(
    name: str,
    size: int,
    *,
    id: str | None = None,
    share: float | None = None,
    description: str | None = None,
    metrics: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    return _given(
        id=id,
        name=name,
        size=size,
        share=share,
        description=description,
        metrics=None if metrics is None else [dict(m) for m in metrics],
    )


def segment_list(segments: Sequence[Mapping[str, Any]], *, title: str | None = None) -> Block:
    return _given(type="segment_list", title=title, segments=[dict(s) for s in segments])


def forecast(
    history: Sequence[tuple[str, Number | None]],
    points: Sequence[tuple[str, Number, Number, Number]],
    *,
    unit: str,
    interval: Literal["day", "week", "month", "quarter", "year"],
    interval_level: float,
    title: str | None = None,
) -> Block:
    """``history`` as ``(time, value)``, ``points`` as ``(time, value, lower, upper)``; ``interval_level``: 0.8."""
    return _given(
        type="forecast",
        title=title,
        unit=unit,
        interval=interval,
        history=[{"t": t, "v": v} for t, v in history],
        forecast=[{"t": t, "v": v, "lower": lo, "upper": hi} for t, v, lo, hi in points],
        interval_level=interval_level,
    )


def anomaly(
    label: str,
    severity: Level,
    *,
    t: str | None = None,
    value: Number | None = None,
    expected: Number | None = None,
    explanation: str | None = None,
) -> dict[str, Any]:
    return _given(
        t=t, label=label, value=value, expected=expected, severity=severity, explanation=explanation
    )


def anomaly_list(
    anomalies: Sequence[Mapping[str, Any]], *, unit: str | None = None, title: str | None = None
) -> Block:
    return _given(type="anomaly_list", title=title, unit=unit, anomalies=[dict(a) for a in anomalies])


def recommendation(title: str, text: str, *, priority: Level = "medium", impact: str | None = None) -> Block:
    return _given(type="recommendation", title=title, text=text, priority=priority, impact=impact)


def narrative(markdown: str) -> Block:
    """CommonMark; the UI drops raw HTML, images and links outside the app."""
    return {"type": "narrative", "markdown": markdown}


def action_proposal(
    id: str,
    title: str,
    *,
    governance_level: int,
    entity: str,
    ids: Sequence[str],
    rationale: str,
    expires_at: str | None = None,
    payload: Mapping[str, Any] | None = None,
) -> ActionProposal:
    """Something a person may approve or reject. The exoskeleton keeps the decision and never executes it."""
    doc: ActionProposal = {
        "id": id,
        "title": title,
        "governance_level": governance_level,
        "target": {"entity": entity, "ids": list(ids)},
        "rationale": rationale,
    }
    if expires_at is not None:
        doc["expires_at"] = expires_at
    if payload is not None:
        doc["payload"] = dict(payload)
    return doc


def proposal_block(proposal_id: str) -> Block:
    """Shows one of the result's action proposals inside an insight."""
    return {"type": "action_proposal", "proposal_id": proposal_id}


def artifact(
    id: str,
    file: str,
    kind: Literal["parquet", "csv", "json", "model_card"],
    *,
    title: str | None = None,
) -> Artifact:
    """A file the tool wrote to ``ctx.artifact(file)``."""
    doc: Artifact = {"id": id, "kind": kind, "file": file}
    if title is not None:
        doc["title"] = title
    return doc

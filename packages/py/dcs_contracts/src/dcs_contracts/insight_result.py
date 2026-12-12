"""InsightResult v1 (SPEC §7.6, §17.6; ``contracts/insight_result.v1.json``; ADR-0082).

What a tool writes to ``/dcs/out``. ``result_errors`` checks a result against the schema, which holds the closed
Vega-Lite subset charts may use, and then what a schema cannot say: IDs are unique; an ``action_proposal`` block
names a proposal of the result; a table's rows use its columns' keys; a chart's channels name fields its data has; a
forecast's value lies within its interval. The runner also passes the run's ID, the tool's ID and the manifest's
``outputs``, so a tool cannot answer for another run or emit a block type it did not declare.

Errors name the JSON path and the rule, never the value.
"""

from __future__ import annotations

from collections.abc import Collection, Iterator
from typing import Any, Final, Literal, NotRequired, TypedDict

from dcs_contracts._contract import ContractError, finish, load, schema_errors

SCHEMA_FILE = "insight_result.v1.json"
SCHEMA_ID = "urn:dcs-pis:contract:insight_result:v1"
ERI_VERSION: Final = "1.0"
ARTIFACTS_DIR = "artifacts"


class InsightResultError(ContractError):
    pass


class Insight(TypedDict):
    id: str
    title: str
    importance: Literal["low", "medium", "high", "critical"]
    blocks: list[dict[str, Any]]
    summary: NotRequired[str]
    evidence: NotRequired[list[dict[str, Any]]]
    confidence: NotRequired[float]


class Target(TypedDict):
    entity: str
    ids: list[str]


class ActionProposal(TypedDict):
    id: str
    title: str
    governance_level: int
    target: Target
    rationale: str
    expires_at: NotRequired[str]
    payload: NotRequired[dict[str, Any]]


class Artifact(TypedDict):
    id: str
    kind: Literal["parquet", "csv", "json", "model_card"]
    file: str
    title: NotRequired[str]


class InsightResult(TypedDict):
    eri_version: Literal["1.0"]
    run_id: str
    tool_id: str
    status: Literal["ok", "partial", "insufficient_data"]
    generated_at: str
    insights: list[Insight]
    message: NotRequired[str]
    action_proposals: NotRequired[list[ActionProposal]]
    artifacts: NotRequired[list[Artifact]]


def schema() -> dict[str, Any]:
    return load(SCHEMA_FILE)


def _duplicates(items: list[dict[str, Any]], key: str, at: str) -> Iterator[str]:
    seen: set[Any] = set()
    for index, item in enumerate(items):
        if item[key] in seen:
            yield f"{at}/{index}/{key}: unique"
        seen.add(item[key])


def _channels(encoding: dict[str, Any]) -> Iterator[tuple[str, dict[str, Any]]]:
    for name, channel in encoding.items():
        if isinstance(channel, list):
            for index, item in enumerate(channel):
                yield f"{name}/{index}", item
        else:
            yield name, channel


def _block_errors(block: dict[str, Any], at: str, proposals: set[str]) -> Iterator[str]:
    kind = block["type"]
    if kind == "action_proposal" and block["proposal_id"] not in proposals:
        yield f"{at}/proposal_id: names no proposal of the result"
    elif kind == "table":
        columns = block["columns"]
        yield from _duplicates(columns, "key", f"{at}/columns")
        keys = {c["key"] for c in columns}
        for index, column in enumerate(columns):
            if column["kind"] == "record" and "entity" not in column:
                yield f"{at}/columns/{index}/entity: required for a record column"
        for index, row in enumerate(block["rows"]):
            if not set(row) <= keys:
                yield f"{at}/rows/{index}: keys outside the columns"
    elif kind == "chart":
        spec = block["spec"]
        fields = {key for row in spec["data"]["values"] for key in row}
        if fields:
            for name, channel in _channels(spec["encoding"]):
                if "field" in channel and channel["field"] not in fields:
                    yield f"{at}/spec/encoding/{name}/field: not in the data"
    elif kind == "forecast":
        for index, point in enumerate(block["forecast"]):
            if not point["lower"] <= point["v"] <= point["upper"]:
                yield f"{at}/forecast/{index}: the value lies outside its interval"


def result_errors(
    doc: Any,
    *,
    run_id: str | None = None,
    tool_id: str | None = None,
    outputs: Collection[str] | None = None,
) -> list[str]:
    """Every rule ``doc`` breaks, at most 20. ``run_id``, ``tool_id`` and ``outputs`` are checked when given."""
    errors = schema_errors(SCHEMA_FILE, doc)
    if errors:
        return errors
    if run_id is not None and doc["run_id"] != run_id:
        errors.append("/run_id: another run's")
    if tool_id is not None and doc["tool_id"] != tool_id:
        errors.append("/tool_id: another tool's")
    proposals = doc.get("action_proposals", [])
    artifacts = doc.get("artifacts", [])
    errors += _duplicates(doc["insights"], "id", "/insights")
    errors += _duplicates(proposals, "id", "/action_proposals")
    errors += _duplicates(artifacts, "id", "/artifacts")
    errors += _duplicates(artifacts, "file", "/artifacts")
    ids = {p["id"] for p in proposals}
    for i, insight in enumerate(doc["insights"]):
        for b, block in enumerate(insight["blocks"]):
            at = f"/insights/{i}/blocks/{b}"
            if outputs is not None and block["type"] not in outputs:
                errors.append(f"{at}/type: not in the manifest's outputs")
            errors += _block_errors(block, at, ids)
    return finish(errors)


def validate_result(
    doc: Any,
    *,
    run_id: str | None = None,
    tool_id: str | None = None,
    outputs: Collection[str] | None = None,
) -> InsightResult:
    errors = result_errors(doc, run_id=run_id, tool_id=tool_id, outputs=outputs)
    if errors:
        raise InsightResultError(errors)
    result: InsightResult = doc
    return result

"""Toolkit recommendations without a database (P3-T5b1, ADR-0092): what a version keeps, how two versions differ,
the panel's thresholds, and how an assessment is asked for."""

from __future__ import annotations

import copy
import uuid
from typing import Any

import pytest

from control_api import toolkit
from control_api.assessment import Thresholds
from control_api.testing import InlineWorkflows
from dcs_contracts.workflows import (
    ASSESS_ALL_ID,
    ASSESS_ALL_WORKFLOW,
    ASSESSMENT_WORKFLOW,
    CONTROL_TASK_QUEUE,
    REASSESS_SIGNAL,
    AssessAllInput,
    AssessmentInput,
)
from ref_tools import manifest as ref_manifest


def row(tool_id: str, status: str, name: str = "") -> dict[str, Any]:
    return {"tool_id": tool_id, "status": status, "name": name or tool_id.title()}


@pytest.mark.parametrize(
    ("before", "after", "expected"),
    [
        ([row("a", "primary")], [row("a", "primary")], []),
        ([], [row("a", "secondary")], [("a", None, "secondary", "added")]),
        ([row("a", "locked")], [], [("a", "locked", None, "removed")]),
        ([row("a", "locked")], [row("a", "primary")], [("a", "locked", "primary", "unlocked")]),
        (
            [row("a", "not_relevant")],
            [row("a", "secondary")],
            [("a", "not_relevant", "secondary", "unlocked")],
        ),
        ([row("a", "primary")], [row("a", "locked")], [("a", "primary", "locked", "locked")]),
        ([row("a", "primary")], [row("a", "secondary")], [("a", "primary", "secondary", "changed")]),
        ([row("a", "locked")], [row("a", "not_relevant")], [("a", "locked", "not_relevant", "changed")]),
        (
            [row("b", "locked"), row("a", "primary")],
            [row("a", "primary"), row("b", "secondary"), row("c", "locked")],
            [("b", "locked", "secondary", "unlocked"), ("c", None, "locked", "added")],
        ),
    ],
)
def test_changes(
    before: list[dict[str, Any]], after: list[dict[str, Any]], expected: list[tuple[Any, ...]]
) -> None:
    got = toolkit.changes(before, after)
    assert [(c["tool_id"], c["from"], c["to"], c["kind"]) for c in got] == expected
    assert all(c["name"] == c["tool_id"].title() for c in got)


def manifest(tool_id: str = "t.revenue") -> Any:
    doc = copy.deepcopy(dict(ref_manifest("ref.revenue_by_month")))
    doc["id"] = tool_id
    doc["requirements"] = {
        "all": [
            {"path": "entities.payment.history.months", "op": "gte", "value": 3},
            {"path": "business_signals.channels", "op": "contains_any", "value": ["online"]},
        ]
    }
    return doc


DRP: dict[str, Any] = {
    "business_signals": {"revenue_model": ["subscription"], "channels": ["Rahul's stall"], "locations": 1},
    "entities": {"payment": {"present": True, "rows": 3, "history": {"months": 2}}},
}


def test_a_version_keeps_numbers_and_flags_never_the_tenants_words() -> None:
    made = toolkit.make(
        [(manifest(), "Revenue")],
        {"industry": "retail.kirana"},
        3,
        (DRP, "sha256:" + "a" * 64, None),
        toolkit.Settings(Thresholds(), 5),
    )
    (it,) = made.items
    assert (it["status"], it["name"], it["eligible"]) == ("locked", "Revenue", False)
    # two months of payments, not three; the channels hold no "online": each requirement as a flag only
    assert it["requirements"] == [{"index": 0, "held": False}, {"index": 1, "held": False}]
    gaps = [g for h in it["unlock_hints"] for g in h["gaps"]]
    assert {g["path"]: g["actual"] for g in gaps} == {
        "entities.payment.history.months": 2,  # a count is kept
        "business_signals.channels": None,  # the tenant's own strings are not
    }
    assert "Rahul" not in str(made.items)
    assert made.tools == {"t.revenue": manifest()["version"]}
    assert (made.drp_hash, made.profile_version, made.scorer) == ("sha256:" + "a" * 64, 3, "rule@1")
    assert made.settings == {"relevant": 0.35, "primary": 0.7, "primary_cap": 5}


def test_without_a_drp_every_requirement_lacks_its_data() -> None:
    made = toolkit.make(
        [(manifest(), "Revenue")], {}, 1, (None, None, None), toolkit.Settings(Thresholds(), 5)
    )
    assert [i["status"] for i in made.items] == ["locked"]
    assert made.drp_hash is None


def test_the_content_hash_is_steady_and_says_what_changed() -> None:
    items = [row("a", "primary")]
    settings = {"relevant": 0.35, "primary": 0.7, "primary_cap": 5}
    first = toolkit.content_hash(items, settings, "rule@1")
    assert first == toolkit.content_hash([dict(reversed(list(items[0].items())))], dict(settings), "rule@1")
    assert first != toolkit.content_hash([row("a", "secondary")], settings, "rule@1")
    assert first != toolkit.content_hash(items, settings | {"primary_cap": 4}, "rule@1")
    assert first != toolkit.content_hash(items, settings, "ml@1")
    assert first.startswith("sha256:") and len(first) == 71


class Panel:
    def __init__(self, values: dict[str, int]) -> None:
        self.values = values

    async def get_int(self, key: str) -> int:
        return self.values[key]


async def test_panel_settings() -> None:
    defaults = await toolkit.panel_settings(None)
    assert (defaults.thresholds.relevant, defaults.thresholds.primary, defaults.primary_cap) == (0.35, 0.7, 5)
    panel = Panel({toolkit.RELEVANT: 60, toolkit.PRIMARY: 40, toolkit.CAP: 2})
    crossed = await toolkit.panel_settings(panel)  # type: ignore[arg-type]
    assert (crossed.thresholds.relevant, crossed.thresholds.primary, crossed.primary_cap) == (0.6, 0.6, 2)


async def test_asking_for_an_assessment_signals_one_workflow_per_tenant() -> None:
    workflows = InlineWorkflows()
    org_id = uuid.uuid4()
    wf_id = await toolkit.request(workflows, org_id, "t_abcdefghij", "person")
    assert wf_id == "wf:assessment:t_abcdefghij:toolkit"
    assert workflows.signalled == [
        (ASSESSMENT_WORKFLOW, AssessmentInput(str(org_id), "t_abcdefghij"), wf_id, "person")
    ]
    assert REASSESS_SIGNAL == "reassess"
    with pytest.raises(ValueError, match="unknown reason"):
        await toolkit.request(workflows, org_id, "t_abcdefghij", "because")


async def test_asking_for_everyones_assessment_signals_one_workflow() -> None:
    workflows = InlineWorkflows()
    assert await toolkit.request_all(workflows, "tools") == ASSESS_ALL_ID == "wf:assessment:all:toolkit"
    assert workflows.signalled == [(ASSESS_ALL_WORKFLOW, AssessAllInput(), ASSESS_ALL_ID, "tools")]
    with pytest.raises(ValueError, match="unknown reason"):
        await toolkit.request_all(workflows, "because")


class Unreachable:
    async def signal_with_start(self, *args: Any, **kwargs: Any) -> str:
        raise RuntimeError("temporal is down")


async def test_a_committed_change_stands_when_temporal_cannot_be_reached(
    caplog: pytest.LogCaptureFixture,
) -> None:
    workflows = InlineWorkflows()
    org = (uuid.uuid4(), "t_abcdefghij")
    assert await toolkit.ask(workflows, "profile", org) is True
    assert await toolkit.ask(workflows, "settings") is True
    assert [(w, a) for w, _, _, a in workflows.signalled] == [
        (ASSESSMENT_WORKFLOW, "profile"),
        (ASSESS_ALL_WORKFLOW, "settings"),
    ]
    with caplog.at_level("WARNING", logger="control_api.toolkit"):
        assert await toolkit.ask(Unreachable(), "tools") is False
    (record,) = [r for r in caplog.records if r.getMessage() == "assessment not requested"]
    assert (record.reason, record.error) == ("tools", "RuntimeError")  # type: ignore[attr-defined]


class FakeClient:
    def __init__(self) -> None:
        self.calls: list[tuple[str, Any, dict[str, Any]]] = []

    async def start_workflow(self, workflow: str, arg: Any, **kwargs: Any) -> Any:
        self.calls.append((workflow, arg, kwargs))
        return type("Handle", (), {"id": kwargs["id"]})()


async def test_workers_signal_through_their_own_client_on_the_control_queue() -> None:
    client = FakeClient()
    org_id = uuid.uuid4()
    await toolkit.request(toolkit.ClientStarter(client), org_id, "t_abcdefghij", "drp")
    assert client.calls == [
        (
            ASSESSMENT_WORKFLOW,
            AssessmentInput(str(org_id), "t_abcdefghij"),
            {
                "id": "wf:assessment:t_abcdefghij:toolkit",
                "task_queue": CONTROL_TASK_QUEUE,
                "start_signal": REASSESS_SIGNAL,
                "start_signal_args": ["drp"],
            },
        )
    ]

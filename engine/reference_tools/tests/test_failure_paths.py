"""The test tools: ref.fail exits 1, ref.slow sleeps past its deadline, ref.insufficient exits 10 with its message,
ref.action proposes one action at the level asked for. The runner's handling of each (retries, timeout, needs data,
the proposal kept) is tested end to end in tool_runner's test_runs_docker.py."""

from __future__ import annotations

import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from dcs_tool_sdk.testing import Sandbox
from ref_tools import action, fail, insufficient, manifest, slow


def test_fail_exits_1_and_logs_only_the_exceptions_type(tmp_path: Path) -> None:
    outcome: Any = Sandbox.for_manifest(tmp_path, manifest("ref.fail")).run(fail.main)
    assert (outcome.code, outcome.result, outcome.progress) == (1, None, [10])
    assert outcome.errors and all("always fails" not in e for e in outcome.errors)
    assert any("AlwaysFails" in e for e in outcome.errors)


def test_slow_sleeps_past_the_deadline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    slept: list[float] = []
    monkeypatch.setattr(time, "sleep", slept.append)
    outcome: Any = Sandbox.for_manifest(tmp_path, manifest("ref.slow")).run(slow.main)
    assert outcome.progress == [10]
    assert slept and slept[0] > slow.PAST_DEADLINE_S  # the deadline is the manifest's 5 s away
    assert outcome.code == 1  # had it woken up, it never emitted


def test_seconds_past_the_deadline() -> None:
    now = datetime(2026, 12, 15, 10, 0, 0, tzinfo=UTC)
    assert slow.seconds_past("2026-12-15T10:00:05Z", now) == 65.0
    assert slow.seconds_past("2026-12-15T09:00:00Z", now) == 60.0  # already past


def test_insufficient_exits_10_with_its_message(tmp_path: Path) -> None:
    outcome: Any = Sandbox.for_manifest(tmp_path, manifest("ref.insufficient")).run(insufficient.main)
    assert (outcome.code, outcome.errors, outcome.progress) == (10, [], [10])
    assert outcome.result["status"] == "insufficient_data"
    assert outcome.result["message"] == insufficient.MESSAGE


@pytest.mark.parametrize("level", [None, 4])
def test_action_proposes_at_the_level_asked_for(tmp_path: Path, level: int | None) -> None:
    params = {} if level is None else {"level": level}
    outcome: Any = Sandbox.for_manifest(tmp_path, manifest("ref.action"), params=params).run(action.main)
    assert (outcome.code, outcome.errors) == (0, [])
    [proposal] = outcome.result["action_proposals"]
    assert proposal["id"] == action.PROPOSAL_ID
    assert proposal["governance_level"] == (2 if level is None else 4)
    assert proposal["target"] == {"entity": "party", "ids": []}
    [insight] = outcome.result["insights"]
    assert insight["blocks"][1] == {"type": "action_proposal", "proposal_id": action.PROPOSAL_ID}


def test_action_refuses_a_level_beyond_4(tmp_path: Path) -> None:
    outcome: Any = Sandbox.for_manifest(tmp_path, manifest("ref.action"), params={"level": 5}).run(
        action.main
    )
    assert outcome.code == 20

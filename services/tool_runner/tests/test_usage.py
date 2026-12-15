"""Counting an attempt's sandbox seconds (P3-T6b, ADR-0094) without a database: whose count, and a count that cannot
be written."""

from __future__ import annotations

import logging
import uuid
from typing import Any

import pytest
from sqlalchemy.exc import OperationalError

from dcs_contracts.workflows import ToolRunInput
from tool_runner.activities import ToolActivities, _used_seconds

RUN = ToolRunInput(
    str(uuid.uuid4()), "t_aaaaaaaaaa", "run_" + "a" * 32, "ref.echo", "0.1.0", {}, "manual", "user:test"
)


def test_the_launchers_seconds_else_the_runners() -> None:
    assert _used_seconds({"event": "exit", "seconds": 1.25}, 9.0) == 1.25
    assert _used_seconds({"event": "exit", "seconds": 3}, 9.0) == 3.0
    for odd in (None, "1.25", True, -1, 10**8):  # not a count the launcher would send
        assert _used_seconds({"event": "exit", "seconds": odd}, 9.0) == 9.0
    assert _used_seconds({"event": "exit"}, -0.5) == 0.0


class DownDb:
    def __init__(self, error: Exception) -> None:
        self.error = error

    def org_tx(self, org_id: uuid.UUID, user_id: uuid.UUID | None) -> Any:
        raise self.error


@pytest.mark.parametrize("error", [OSError("down"), OperationalError("INSERT", {}, Exception("gone"))])
async def test_a_count_that_cannot_be_written_never_fails_the_run(
    error: Exception, caplog: pytest.LogCaptureFixture
) -> None:
    acts = ToolActivities(None, DownDb(error), None, None, None, None)  # type: ignore[arg-type]
    with caplog.at_level(logging.WARNING, logger="tool_runner.activities"):
        await acts._count(RUN, 2, 1.25)
    (record,) = caplog.records
    assert record.getMessage() == "sandbox usage not counted"
    facts = {"run_id": record.run_id, "attempt": record.attempt, "error": record.error}  # type: ignore[attr-defined]
    assert facts == {"run_id": RUN.run_id, "attempt": 2, "error": type(error).__name__}

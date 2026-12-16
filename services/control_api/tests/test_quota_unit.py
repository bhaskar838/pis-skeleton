"""The sandbox-minute quota without a database (P3-T7d2, ADR-0104): what the month's seconds reached, who is told
and in which words."""

from __future__ import annotations

from decimal import Decimal

import pytest

from control_api import quota
from control_api.notifications import EVENT_TYPES
from dcs_authz import default_policy


@pytest.mark.parametrize(
    ("seconds", "allowed", "reached"),
    [
        ("0", 3000, None),
        ("143999.999", 3000, None),  # just under 80% of 3000 minutes
        ("144000", 3000, "alert"),
        ("179999.999", 3000, "alert"),
        ("180000", 3000, "spent"),
        ("250000", 3000, "spent"),  # a run already going may take a month past its quota
        ("0", 0, "spent"),  # 0 refuses every run
        ("47.9", 1, None),
        ("48", 1, "alert"),
    ],
)
def test_what_the_months_seconds_reached(seconds: str, allowed: int, reached: str | None) -> None:
    assert quota.level(Decimal(seconds), allowed) == reached


def test_the_people_told_are_those_who_manage_tools() -> None:
    assert quota.managers(default_policy()) == ["admin", "owner"]


def test_the_words_say_what_was_used_and_what_follows() -> None:
    alert = quota.message("alert", Decimal("2400.0"), 3000)
    assert alert.startswith(
        "Your organisation's tool runs have used 2400.0 of its 3000 sandbox minutes this month"
    )
    assert "Once all of them are used" in alert
    assert quota.message("spent", Decimal("3001.5"), 3000).endswith(
        "New runs are refused until the month ends."
    )
    assert all(event in EVENT_TYPES for event in quota.EVENTS.values())

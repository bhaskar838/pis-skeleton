"""What a run may use, what it is told and what its end means (``tool_runner.plan``, ADR-0088)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from tool_runner import plan

CAPS = plan.Caps(cpu_millis=2000, memory_mib=4096, timeout_s=900, out_mib=200, retries=2)


@pytest.mark.parametrize(
    ("text", "millis"),
    [("500m", 500), ("0.5", 500), ("2", 2000), ("1.25", 1250), ("0.001", 1), ("16", 16000)],
)
def test_cpu_in_the_manifests_forms(text: str, millis: int) -> None:
    assert plan.cpu_millis(text) == millis


@pytest.mark.parametrize("text", ["", "0.5m", "1.2345", "-1", "1e3", "two", "500M"])
def test_cpu_that_is_not_an_amount(text: str) -> None:
    with pytest.raises(ValueError, match="CPU"):
        plan.cpu_millis(text)


@pytest.mark.parametrize(("text", "mib"), [("256Mi", 256), ("4Gi", 4096), ("1Mi", 1)])
def test_memory_in_mib(text: str, mib: int) -> None:
    assert plan.memory_mib(text) == mib


@pytest.mark.parametrize("text", ["256", "256MB", "0Mi", "4G", "1.5Gi"])
def test_memory_that_is_not_an_amount(text: str) -> None:
    with pytest.raises(ValueError, match="memory"):
        plan.memory_mib(text)


def compute(**changes: Any) -> dict[str, Any]:
    return {"cpu": "0.5", "memory": "256Mi", "timeout_s": 60, "retries": 1} | changes


def test_limits_within_the_caps() -> None:
    limits = plan.limits(compute(), CAPS)
    assert limits == plan.Limits(cpus=0.5, memory_mib=256, timeout_s=60, out_mib=200, attempts=2)
    assert limits.spec() == {"cpus": 0.5, "memory_mib": 256, "timeout_s": 60, "out_mib": 200}
    assert plan.limits(compute(cpu="2", memory="4Gi", timeout_s=900), CAPS).cpus == 2.0  # at the caps


def test_retries_are_capped_not_refused() -> None:
    assert plan.limits(compute(retries=5), CAPS).attempts == 3
    assert plan.limits(compute(retries=0), CAPS).attempts == 1
    assert plan.limits(compute(retries=-1), CAPS).attempts == 1


@pytest.mark.parametrize(
    "changes", [{"cpu": "2001m"}, {"memory": "5Gi"}, {"timeout_s": 901}, {"timeout_s": 0}, {"cpu": "0"}]
)
def test_more_than_a_cap_is_refused_never_cut_down(changes: dict[str, Any]) -> None:
    with pytest.raises(plan.Refused) as refused:
        plan.limits(compute(**changes), CAPS)
    assert (refused.value.status, refused.value.failure) == ("failed", "compute_above_cap")


@pytest.mark.parametrize("bad", [{}, {"cpu": "lots"}, {"timeout_s": "soon"}, {"memory": None}])
def test_a_manifest_without_a_readable_compute_is_refused(bad: dict[str, Any]) -> None:
    doc = {} if not bad else compute(**bad)
    with pytest.raises(plan.Refused, match="invalid_manifest"):
        plan.limits(doc, CAPS)


def test_locale_from_the_business_profile() -> None:
    profile = {
        "currency": "INR",
        "timezone": "Asia/Kolkata",
        "fiscal_year_start": "04-01",
        "industry": "fitness",
    }
    assert plan.locale("IN", profile) == {
        "currency": "INR",
        "timezone": "Asia/Kolkata",
        "number_format": "en_IN",
        "fiscal_year_start": "04-01",
    }


def test_locale_without_a_profile_says_so_instead_of_guessing() -> None:
    assert plan.locale("ZZ", {}) == {
        "currency": "XXX",  # ISO 4217: no currency
        "timezone": "UTC",
        "number_format": "en_US",
        "fiscal_year_start": "01-01",
    }


@pytest.mark.parametrize(
    "profile",
    [
        {"currency": "inr", "timezone": "asia/kolkata", "fiscal_year_start": "13-01"},
        {"currency": 356, "timezone": "Not A Zone!", "fiscal_year_start": None},
        {"timezone": "Europe/" + "x" * 80},
    ],
)
def test_profile_values_the_request_would_refuse_fall_back(profile: dict[str, Any]) -> None:
    got = plan.locale("GB", profile)
    assert (got["currency"], got["timezone"], got["fiscal_year_start"]) == ("XXX", "UTC", "01-01")
    assert got["number_format"] == "en_GB"


def test_deadline_in_the_requests_form() -> None:
    assert plan.deadline(datetime(2026, 12, 12, 9, 5, 3, 120, tzinfo=UTC)) == "2026-12-12T09:05:03.000120Z"


EXIT = {"event": "exit", "code": 0, "timed_out": False, "oom_killed": False}


@pytest.mark.parametrize(
    ("event", "problem", "expected"),
    [
        (EXIT, None, plan.Outcome("succeeded", keep_result=True)),
        (EXIT, "no_result", plan.Outcome("failed", "no_result")),
        (EXIT, "invalid_result", plan.Outcome("failed", "invalid_result")),
        (EXIT, "output_unreadable", plan.Outcome("failed", "output_unreadable")),
        (EXIT | {"code": 10}, None, plan.Outcome("needs_data", keep_result=True)),
        (EXIT | {"code": 10}, "no_result", plan.Outcome("needs_data")),
        (EXIT | {"code": 20}, None, plan.Outcome("invalid_params", "invalid_params")),
        (EXIT | {"code": 1}, "no_result", plan.Outcome("failed", "tool_error", retryable=True)),
        (EXIT | {"code": 137}, None, plan.Outcome("failed", "tool_error", retryable=True)),
        (EXIT | {"code": 137, "oom_killed": True}, None, plan.Outcome("failed", "out_of_memory")),
        (EXIT | {"code": 137, "timed_out": True}, None, plan.Outcome("timed_out", "timeout")),
        (
            {"event": "error", "stage": "pull", "status": 404},
            None,
            plan.Outcome("failed", "sandbox_error", True),
        ),
        (None, None, plan.Outcome("failed", "sandbox_lost", retryable=True)),
    ],
)
def test_outcome_of_a_runs_end(
    event: dict[str, Any] | None, problem: str | None, expected: plan.Outcome
) -> None:
    assert plan.outcome(event, problem) == expected

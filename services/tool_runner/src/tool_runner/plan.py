"""What a run may use, what it is told and what its end means (P3-T7b2, ADR-0088). Pure functions, no I/O.

- ``limits``: the manifest's compute against the panel's caps (Engine bay). A manifest that asks for more than a cap
  is refused (``compute_above_cap``), never cut down: a tool given less memory or time than it asked for fails in
  ways nobody can read. Retries are capped instead: fewer attempts change nothing about one attempt.
- ``locale``: the business profile's currency, time zone and fiscal year start, which are all optional. Without
  them: ``XXX`` (ISO 4217's "no currency": core has no base amounts either, ADR-0058), ``UTC`` and ``01-01``. The
  number format is the country's locale where the DSL knows one (as for amounts, ADR-0066), else ``en_US``.
- ``outcome``: the launcher's last event and the tool's result file → the run's status and reason code. Exit codes
  are the ERI's (0, 10, 20); any other is the tool failing, which the manifest's retries may help. A run that ran out
  of time or memory, or broke the contract, would do the same again.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

from dcs_contracts.tool_run_request import EXIT_INSUFFICIENT_DATA, EXIT_INVALID_PARAMS, EXIT_OK
from dcs_dsl.formats import AMOUNT_LOCALES

CPU: Final = re.compile(r"^(?:(?P<milli>[1-9][0-9]{0,4})m|(?P<cores>[0-9]{1,2}(?:\.[0-9]{1,3})?))$")
MEMORY: Final = re.compile(r"^(?P<n>[1-9][0-9]{0,5})(?P<unit>Mi|Gi)$")
CURRENCY: Final = re.compile(r"^[A-Z]{3}$")
TIMEZONE: Final = re.compile(r"^(UTC|[A-Z][A-Za-z_]+(/[A-Za-z0-9_+-]+){1,2})$")  # the ToolRunRequest's rule
FISCAL_START: Final = re.compile(r"^(0[1-9]|1[0-2])-(0[1-9]|[12][0-9]|3[01])$")
NO_CURRENCY: Final = "XXX"
MAX_LOCALE_TEXT: Final = 64  # the ToolRunRequest's longest time zone


class Refused(Exception):  # noqa: N818 - a run refused before it starts, as the workflows' other refusals
    """The run cannot start as asked: ``status`` is its final status, ``failure`` the reason code."""

    def __init__(self, failure: str, status: str = "failed") -> None:
        super().__init__(failure)
        self.failure = failure
        self.status = status


@dataclass(frozen=True)
class Caps:
    """The Engine bay's caps: the most one run may ask for, and how many retries it may have."""

    cpu_millis: int
    memory_mib: int
    timeout_s: int
    out_mib: int
    retries: int


@dataclass(frozen=True)
class Limits:
    cpus: float
    memory_mib: int
    timeout_s: int
    out_mib: int
    attempts: int  # one plus the retries

    def spec(self) -> dict[str, Any]:
        """The launcher's ``limits``."""
        return {
            "cpus": self.cpus,
            "memory_mib": self.memory_mib,
            "timeout_s": self.timeout_s,
            "out_mib": self.out_mib,
        }


def cpu_millis(text: str) -> int:
    """``500m``, ``0.5`` or ``2`` (the manifest's forms) in thousandths of a CPU."""
    match = CPU.fullmatch(text)
    if match is None:
        raise ValueError("not a CPU amount")
    if match["milli"]:
        return int(match["milli"])
    whole, _, fraction = match["cores"].partition(".")
    return int(whole) * 1000 + int(fraction.ljust(3, "0") or 0)


def memory_mib(text: str) -> int:
    """``256Mi`` or ``4Gi`` in MiB."""
    match = MEMORY.fullmatch(text)
    if match is None:
        raise ValueError("not a memory amount")
    return int(match["n"]) * (1024 if match["unit"] == "Gi" else 1)


def limits(compute: Mapping[str, Any], caps: Caps) -> Limits:
    try:
        cpu, memory = cpu_millis(str(compute["cpu"])), memory_mib(str(compute["memory"]))
        timeout, retries = int(compute["timeout_s"]), int(compute["retries"])
    except (KeyError, TypeError, ValueError):
        raise Refused("invalid_manifest") from None
    if cpu < 1 or cpu > caps.cpu_millis or memory > caps.memory_mib or not 1 <= timeout <= caps.timeout_s:
        raise Refused("compute_above_cap")
    return Limits(cpu / 1000, memory, timeout, caps.out_mib, 1 + max(0, min(retries, caps.retries)))


def number_format(country: str) -> str:
    own = sorted(name for name in AMOUNT_LOCALES if name.endswith(f"_{country.upper()}"))
    return own[0] if own else "en_US"


def locale(country: str, profile: Mapping[str, Any]) -> dict[str, str]:
    def kept(key: str, rule: re.Pattern[str], fallback: str) -> str:
        value = profile.get(key)
        return (
            value
            if isinstance(value, str) and len(value) <= MAX_LOCALE_TEXT and rule.fullmatch(value)
            else fallback
        )

    return {
        "currency": kept("currency", CURRENCY, NO_CURRENCY),
        "timezone": kept("timezone", TIMEZONE, "UTC"),
        "number_format": number_format(country),
        "fiscal_year_start": kept("fiscal_year_start", FISCAL_START, "01-01"),
    }


def deadline(at: datetime) -> str:
    """The ToolRunRequest's form: UTC with a ``Z``, to the microsecond."""
    return at.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


@dataclass(frozen=True)
class Outcome:
    status: str  # succeeded | needs_data | invalid_params | failed | timed_out
    failure: str | None = None
    retryable: bool = False
    keep_result: bool = False  # store the result file's insights, artifacts and proposals


SUCCEEDED: Final = Outcome("succeeded", keep_result=True)


def outcome(event: Mapping[str, Any] | None, result_problem: str | None) -> Outcome:
    """The run's end from the launcher's last event (``exit``, ``error`` or none) and what is wrong with the result
    file (``None``: it is there and keeps the contract; ``no_result``; ``invalid_result``; ``output_unreadable``)."""
    if event is None:
        return Outcome("failed", "sandbox_lost", retryable=True)
    if event.get("event") == "error":
        return Outcome("failed", "sandbox_error", retryable=True)
    if event.get("timed_out"):
        return Outcome("timed_out", "timeout")
    if event.get("oom_killed"):
        return Outcome("failed", "out_of_memory")
    code = event.get("code")
    if code == EXIT_INVALID_PARAMS:
        return Outcome("invalid_params", "invalid_params")
    if code == EXIT_INSUFFICIENT_DATA:  # the result, when there is a valid one, says what is missing
        return Outcome("needs_data", keep_result=result_problem is None)
    if code != EXIT_OK:
        return Outcome("failed", "tool_error", retryable=True)
    if result_problem is not None:
        return Outcome("failed", result_problem)
    return SUCCEEDED

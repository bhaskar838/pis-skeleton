"""What DCS asks for about a Tally company, read after read (P5-T7b, ADR-0163): never more than Tally must make again,
and never less than what may have changed."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest

from acquire_worker.bridge import Asking, BridgeBundle
from acquire_worker.tally import (
    MASTERS,
    MONTHS_PER_EXPORT,
    WHOLE_DAYS,
    WINDOW_DAYS,
    TallyReader,
    lacking,
    merged,
    month_end,
    year_of,
)
from control_api.config import SETTINGS_BY_KEY
from dcs_contracts.bridge.v1 import bridge_pb2 as pb
from dcs_contracts.workflows import TALLY_BUNDLE

READER = TallyReader()
PANEL = {key: SETTINGS_BY_KEY[key].default for key in READER.panel}
NOW = datetime(2026, 12, 24, 5, 30, tzinfo=UTC)
COMPANY = {"guid": "guid-1", "name": "Arjun Traders"}
BOOKS: dict[str, Any] = {"company": COMPANY}
IDS = pb.TallyAlterationIds(masters=11, vouchers=250)
LATER = pb.TallyAlterationIds(masters=11, vouchers=300)


def asking(state: Mapping[str, Any] | None = None, now: datetime = NOW, **settings: Any) -> Asking:
    return Asking({**BOOKS, **settings}, state, now, PANEL)


def days(job: pb.Job) -> list[tuple[str, str]]:
    return [(r.first_day, r.last_day) for r in job.export_tally.day_book]


def ended(
    ids: pb.TallyAlterationIds | None = IDS,
    outcome: int = pb.JOB_OUTCOME_SUCCEEDED,
    came: tuple[tuple[str, str], ...] = (),
) -> pb.JobFinished:
    finished = pb.JobFinished(outcome=outcome, tally_exported=pb.TallyExported())  # type: ignore[arg-type]
    if ids is not None:
        finished.tally_exported.alteration_ids.CopyFrom(ids)
    for first, last in came:
        book = pb.TallyExportPart(day_book=pb.DateRange(first_day=first, last_day=last))
        finished.parts.append(pb.Part(chunk_count=1, tally_export=book))
    return finished


def read(asked: Asking, finished: pb.JobFinished) -> Mapping[str, Any]:
    """One read as the worker makes it: planned, answered, remembered."""
    return READER.remember(asked, READER.job(asked), finished)


def test_the_first_read_is_three_financial_years_and_every_master() -> None:
    export = READER.job(asking()).export_tally
    assert (export.company.guid, export.company.name) == ("guid-1", "Arjun Traders")
    assert list(export.masters) == [m for m, _ in MASTERS] and export.masters[0] == pb.TALLY_MASTER_GROUPS
    assert {m for m, _ in MASTERS} == set(pb.TallyMaster.values()) - {pb.TALLY_MASTER_UNSPECIFIED}
    assert days(READER.job(asking())) == [("2024-04-01", "2027-03-31")]
    assert export.months_per_export == 1 and not export.HasField("unless_unchanged")


@pytest.mark.parametrize(
    ("settings", "now", "want"),
    [
        ({"from_day": "2022-04-01"}, NOW, ("2022-04-01", "2027-03-31")),
        ({"year_starts": 1}, NOW, ("2024-01-01", "2026-12-31")),
        (
            {},
            datetime(2027, 3, 31, 12, tzinfo=UTC),
            ("2024-04-01", "2028-03-31"),
        ),  # April in some offices already
        ({}, datetime(2027, 4, 1, 12, tzinfo=UTC), ("2025-04-01", "2028-03-31")),
        ({"from_day": "2030-01-01"}, NOW, ("2026-12-24", "2027-03-31")),
    ],
)
def test_from_the_owners_first_day_to_the_end_of_the_year(
    settings: dict[str, Any], now: datetime, want: tuple[str, str]
) -> None:
    assert days(READER.job(asking(now=now, **settings))) == [want]


def test_a_later_read_is_the_last_weeks_unless_nothing_changed() -> None:
    state = read(asking(), ended())
    tomorrow = asking(state, NOW + timedelta(days=1))
    job = READER.job(tomorrow)
    assert days(job) == [("2026-10-25", "2026-12-31")]
    assert job.export_tally.unless_unchanged == IDS and len(job.export_tally.masters) == len(MASTERS)
    # an owner who reads from last month has nothing earlier asked for
    recent = asking(read(asking(from_day="2026-12-01"), ended()), NOW, from_day="2026-12-01")
    assert days(READER.job(recent)) == [("2026-12-01", "2026-12-31")]
    # what was read is what the next one is compared with
    state = read(tomorrow, ended(LATER))
    assert READER.job(asking(state, NOW + timedelta(days=2))).export_tally.unless_unchanged == LATER


def test_two_whole_years_are_read_again_every_week_if_anything_changed_since() -> None:
    state = read(asking(), ended())
    state = read(asking(state, NOW + timedelta(days=3)), ended(LATER))
    week = asking(state, NOW + timedelta(days=7))
    job = READER.job(week)
    assert days(job) == [("2025-04-01", "2027-03-31")]
    assert job.export_tally.unless_unchanged == IDS  # the last whole read's, not the last read's
    state = read(week, ended(LATER))
    after = asking(state, NOW + timedelta(days=8))
    assert days(READER.job(after)) == [("2026-11-01", "2027-01-31")]
    # nothing changed for a week: the look counts as the whole read
    again = asking(state, NOW + timedelta(days=14))
    assert READER.job(again).export_tally.unless_unchanged == LATER
    state = read(again, ended(LATER, pb.JOB_OUTCOME_UNCHANGED))
    assert state["whole_at"] == again.now.isoformat()
    # a new financial year moves the two years
    april = asking(state, datetime(2027, 4, 20, tzinfo=UTC))
    assert days(READER.job(april)) == [("2026-04-01", "2028-03-31")]


def test_what_an_answer_lacked_is_asked_for_until_it_came() -> None:
    first = asking()
    months = (
        ("2024-04-01", "2024-07-31"),
        ("2024-09-01", "2026-12-31"),
    )  # August failed; 2027 holds nothing yet
    state = read(first, ended(outcome=pb.JOB_OUTCOME_PARTIAL, came=months))
    assert state["owed"] == [["2024-08-01", "2024-08-31"], ["2027-01-01", "2027-03-31"]]
    assert state["ids"] is None and state["whole_ids"] is None
    second = asking(state, NOW + timedelta(days=1))
    job = READER.job(second)
    assert days(job) == [("2024-08-01", "2024-08-31"), ("2026-10-25", "2027-03-31")]
    assert not job.export_tally.HasField("unless_unchanged")
    # it failed again: it stays owed, and the rest is not read whole each time
    failed = read(second, ended(outcome=pb.JOB_OUTCOME_PARTIAL, came=(("2026-10-25", "2026-12-31"),)))
    assert failed["owed"] == state["owed"]
    came = read(second, ended())
    assert came["owed"] == [] and came["ids"] == [11, 250]
    assert READER.job(asking(came, NOW + timedelta(days=2))).export_tally.unless_unchanged == IDS


def test_an_earlier_first_day_is_read_once() -> None:
    state = read(asking(), ended())
    earlier = asking(state, NOW + timedelta(days=1), from_day="2020-04-01")
    job = READER.job(earlier)
    assert days(job) == [("2020-04-01", "2024-03-31"), ("2026-10-25", "2026-12-31")]
    assert not job.export_tally.HasField("unless_unchanged")
    state = read(earlier, ended())
    assert days(READER.job(asking(state, NOW + timedelta(days=2), from_day="2020-04-01"))) == [
        ("2026-10-26", "2026-12-31")
    ]
    # and a later one takes nothing back
    assert READER.job(asking(state, NOW + timedelta(days=2))).export_tally.HasField("unless_unchanged")


def test_a_tally_that_names_no_changes_is_read_every_time() -> None:
    state = read(asking(), ended(ids=None))
    assert not READER.job(asking(state, NOW + timedelta(days=1))).export_tally.HasField("unless_unchanged")


@pytest.mark.parametrize(
    "state",
    [
        {"company": "guid-2", "whole_at": NOW.isoformat(), "since": "2024-04-01"},  # another company's
        {"company": "guid-1"},
        {"company": "guid-1", "whole_at": "soon", "since": "2024-04-01"},
    ],
)
def test_a_state_that_says_nothing_of_this_company_is_none(state: dict[str, Any]) -> None:
    assert days(READER.job(asking(state))) == [("2024-04-01", "2027-03-31")]


def test_a_state_half_readable_owes_and_knows_nothing_it_does_not_say() -> None:
    state = {**read(asking(), ended()), "owed": [["2024-13-01", "x"]], "ids": "11"}
    job = READER.job(asking(state, NOW + timedelta(days=1)))
    assert len(days(job)) == 1 and not job.export_tally.HasField("unless_unchanged")


@pytest.mark.parametrize(
    ("settings", "says"),
    [
        ({"company": None}, "no Tally company"),
        ({"company": {"guid": "guid-1", "name": ""}}, "no Tally company"),
        ({"from_day": "last April"}, "first day is not a day"),
        ({"from_day": 20240401}, "first day is not a day"),
        ({"year_starts": 13}, "starts in no month"),
        ({"year_starts": True}, "starts in no month"),
    ],
)
def test_settings_that_do_not_say_what_to_read(settings: dict[str, Any], says: str) -> None:
    with pytest.raises(ValueError, match=says):
        READER.job(asking(**settings))


def part(**report: Any) -> pb.Part:
    return pb.Part(chunk_count=1, tally_export=pb.TallyExportPart(**report))


def test_an_answer_is_one_file_its_groups_before_its_ledgers() -> None:
    finished = pb.JobFinished(
        parts=[
            *(part(masters=m) for m, _ in MASTERS),
            part(day_book=pb.DateRange(first_day="2026-12-01", last_day="2026-12-31")),
        ]
    )
    (bundle,) = READER.files(finished)
    assert isinstance(bundle, BridgeBundle) and bundle.media_type == TALLY_BUNDLE
    names = [m.name for m in bundle.members]
    assert names[0] == "masters-groups.xml" and names[-1] == "vouchers-2026-12-01.xml"
    # the parser reads them in the order of their names
    assert sorted(names).index("masters-groups.xml") < sorted(names).index("masters-ledgers.xml")
    assert [m.part for m in bundle.members] == list(finished.parts)


def test_ledgers_are_left_out_where_tally_could_not_give_their_groups() -> None:
    ledgers, units = part(masters=pb.TALLY_MASTER_LEDGERS), part(masters=pb.TALLY_MASTER_UNITS)

    def names(outcome: pb.JobOutcome, *parts: pb.Part) -> list[str]:
        return [m.name for b in READER.files(pb.JobFinished(outcome=outcome, parts=parts)) for m in b.members]

    assert names(pb.JOB_OUTCOME_PARTIAL, ledgers) == []
    assert names(pb.JOB_OUTCOME_PARTIAL, ledgers, units) == ["masters-units.xml"]
    # it gave everything it has: a company without a group of its own, whose ledgers are under Tally's
    assert names(pb.JOB_OUTCOME_SUCCEEDED, ledgers, units) == ["masters-ledgers.xml", "masters-units.xml"]
    assert names(pb.JOB_OUTCOME_SUCCEEDED) == []


def test_a_part_of_another_kind_is_no_answer() -> None:
    for wrong in (pb.Part(file=pb.FilePart()), pb.Part(), part(masters=99)):
        with pytest.raises(ValueError, match="no export of Tally"):
            READER.files(pb.JobFinished(parts=[wrong]))


def day(text: str) -> date:
    return date.fromisoformat(text)


def test_days() -> None:
    def ranges(*texts: str) -> list[tuple[date, date]]:
        return [(day(t[:10]), day(t[11:])) for t in texts]

    assert merged(
        ranges("2026-03-01/2026-03-31", "2026-01-01/2026-01-31", "2026-02-01/2026-02-10")
    ) == ranges("2026-01-01/2026-02-10", "2026-03-01/2026-03-31")
    apart = ranges(*(f"2026-{m:02}-01/2026-{m:02}-0{2 if m != 5 else 9}" for m in range(1, 13)))
    assert merged(apart, 12) == apart
    joined = merged(apart, 11)
    assert len(joined) == 11 and ranges("2026-05-01/2026-06-02")[0] in joined
    asked = ranges("2026-01-01/2026-03-31")
    assert lacking(asked, []) == asked and lacking(asked, asked) == [] and lacking([], asked) == []
    assert lacking(
        asked, ranges("2025-12-01/2026-01-31", "2026-03-01/2026-04-30", "2027-01-01/2027-01-02")
    ) == ranges("2026-02-01/2026-02-28")
    assert [month_end(day(d)) for d in ("2024-02-10", "2026-12-31")] == [day("2024-02-29"), day("2026-12-31")]
    assert year_of(day("2026-03-31"), 4) == (day("2025-04-01"), day("2026-03-31"))


def test_the_panels_values_are_the_plans() -> None:
    values = Asking(BOOKS, None, NOW, {WINDOW_DAYS: 5, WHOLE_DAYS: 30, MONTHS_PER_EXPORT: 3})
    assert READER.job(values).export_tally.months_per_export == 3
    state = READER.remember(values, READER.job(values), ended())
    later = Asking(BOOKS, state, NOW + timedelta(days=20), values.panel)
    assert days(READER.job(later)) == [("2027-01-07", "2027-01-31")]

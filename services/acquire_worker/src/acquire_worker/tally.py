"""What DCS asks a paired machine about a Tally company, and when (P5-T7b, ADR-0163).

Tally has no list of what changed: only two numbers a company keeps, which grow with every change to its masters and to
its vouchers. So DCS reads by days, and lets those numbers say when there is nothing to read:

* **the first read**: every master, and the Day Book from the owner's first day (three financial years) to the last day
  of the current one, a month at a time;
* **each later one**: the masters, and the Day Book of the last ``wheels.tally_window_days`` days to the end of this
  month (a day more, wherever the office is). Nothing at all while the company's numbers are those of the last read;
* **every** ``wheels.tally_whole_days`` **days**: the current and the previous financial year again, for the voucher
  somebody dated back, or changed long after its day. Nothing while the numbers are those of the last such read;
* **what an answer lacked** (Tally could not export a month) is asked for again next time, and until it has come the
  numbers are not trusted to say that nothing is new. So is what came before the first day, once the owner sets an
  earlier one.

A source's settings::

    {"company": {"guid": "...", "name": "..."}, "from_day": "2024-04-01", "year_starts": 4}

An answer is one file (``tally-bundle``): every export of the job, for the parser to read as one. A ledger says what it
is by its groups. Where Tally could not give those, its ledgers are left out until it can: read alone, every customer
under a group of the business's own would stop being one. Where it says there are none, they come: they are then under
Tally's own groups, which the parser knows by name.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any, Final

from acquire_worker.bridge import Asking, BridgeBundle, BridgeFile
from dcs_contracts.bridge.v1 import bridge_pb2 as pb
from dcs_contracts.workflows import TALLY_BUNDLE

ADAPTER: Final = "tally"
WINDOW_DAYS: Final = "wheels.tally_window_days"
WHOLE_DAYS: Final = "wheels.tally_whole_days"
MONTHS_PER_EXPORT: Final = "wheels.tally_months_per_export"
FILE_NAME: Final = "tally-export.zip"
MASTERS: Final = (  # in the order they are asked for; each one's name in the bundle
    (pb.TALLY_MASTER_GROUPS, "groups"),
    (pb.TALLY_MASTER_LEDGERS, "ledgers"),
    (pb.TALLY_MASTER_STOCK_GROUPS, "stock-groups"),
    (pb.TALLY_MASTER_STOCK_ITEMS, "stock-items"),
    (pb.TALLY_MASTER_UNITS, "units"),
    (pb.TALLY_MASTER_GODOWNS, "godowns"),
    (pb.TALLY_MASTER_COST_CENTRES, "cost-centres"),
    (pb.TALLY_MASTER_VOUCHER_TYPES, "voucher-types"),
    (pb.TALLY_MASTER_CURRENCIES, "currencies"),
)
YEARS: Final = 3  # financial years of a first read, the current one among them, when the owner names no day
APRIL: Final = 4  # the financial year's first month in India, where Tally is at home
MAX_RANGES: Final = 10  # ExportTally.day_book
DAY: Final = timedelta(days=1)

Days = tuple[date, date]  # the first and the last, both read


# ------------------------------------------------------------------------------------------------------- days
def merged(ranges: Iterable[Days], most: int = MAX_RANGES) -> list[Days]:
    """The same days in order, touching ranges as one; at most ``most``, those closest together joined."""
    out: list[Days] = []
    for first, last in sorted(ranges):
        if out and first <= out[-1][1] + DAY:
            out[-1] = (out[-1][0], max(out[-1][1], last))
        else:
            out.append((first, last))
    while len(out) > most:
        at = min(range(1, len(out)), key=lambda i: out[i][0] - out[i - 1][1])
        out[at - 1 : at + 1] = [(out[at - 1][0], out[at][1])]
    return out


def lacking(asked: Iterable[Days], came: Iterable[Days]) -> list[Days]:
    """The days asked for that did not come."""
    out: list[Days] = []
    there = merged(came, most=1 << 30)
    for first, last in merged(asked, most=1 << 30):
        at = first
        for began, ended in there:
            if ended < at or began > last:
                continue
            if began > at:
                out.append((at, began - DAY))
            at = ended + DAY
        if at <= last:
            out.append((at, last))
    return out


def month_end(day: date) -> date:
    return (day.replace(day=28) + timedelta(days=4)).replace(day=1) - DAY


def year_of(day: date, starts: int) -> Days:
    """The financial year a day is in."""
    first = date(day.year if day.month >= starts else day.year - 1, starts, 1)
    return first, date(first.year + 1, starts, 1) - DAY


def years_back(first: date, years: int) -> date:
    return first.replace(year=first.year - years)


def _days(value: Any) -> list[Days]:
    """Ranges as a state keeps them; one that is not a list of days is none."""
    try:
        found = [(date.fromisoformat(a), date.fromisoformat(b)) for a, b in value or ()]
    except (TypeError, ValueError):
        return []
    return [(a, b) for a, b in found if a <= b]


def _ranges(message: Iterable[pb.DateRange]) -> list[Days]:
    return [(date.fromisoformat(r.first_day), date.fromisoformat(r.last_day)) for r in message]


# --------------------------------------------------------------------------------------------- what is known
@dataclass(frozen=True)
class Books:
    """What the owner chose: a company, and from which day."""

    guid: str
    name: str
    from_day: date
    year_starts: int

    @classmethod
    def of(cls, settings: Mapping[str, Any], today: date) -> Books:
        company, starts = settings.get("company"), settings.get("year_starts", APRIL)
        if not isinstance(company, Mapping) or not all(
            isinstance(company.get(k), str) and company[k] for k in ("guid", "name")
        ):
            raise ValueError("the source names no Tally company")
        if type(starts) is not int or not 1 <= starts <= 12:
            raise ValueError("the source's financial year starts in no month")
        if (chosen := settings.get("from_day")) is None:
            first = years_back(year_of(today, starts)[0], YEARS - 1)
        else:
            try:
                first = date.fromisoformat(chosen)
            except (TypeError, ValueError):
                raise ValueError("the source's first day is not a day") from None
        return cls(company["guid"], company["name"], min(first, today), starts)


Ids = tuple[int, int]  # the company's last change to its masters, and to its vouchers


@dataclass(frozen=True)
class Known:
    """What was read before (``sync_state``)."""

    ids: Ids | None  # at the last read; None: Tally does not say, or the read lacked something
    whole_ids: Ids | None  # at the last read of two whole financial years
    whole_at: datetime
    since: date  # the first day that was ever asked for
    owed: list[Days]  # days asked for that never came

    @classmethod
    def of(cls, state: Mapping[str, Any] | None, books: Books) -> Known | None:
        """None: nothing is known of this company, which is then read from its first day."""
        if state is None or state.get("company") != books.guid:
            return None
        try:
            whole_at = datetime.fromisoformat(state["whole_at"])
            since = date.fromisoformat(state["since"])
        except (KeyError, TypeError, ValueError):
            return None
        return cls(
            _ids(state.get("ids")), _ids(state.get("whole_ids")), whole_at, since, _days(state.get("owed"))
        )

    def state(self, books: Books) -> dict[str, Any]:
        return {
            "company": books.guid,
            "ids": self.ids and list(self.ids),
            "whole_ids": self.whole_ids and list(self.whole_ids),
            "whole_at": self.whole_at.isoformat(),
            "since": self.since.isoformat(),
            "owed": [[a.isoformat(), b.isoformat()] for a, b in self.owed],
        }


def _ids(value: Any) -> Ids | None:
    if isinstance(value, Sequence) and len(value) == 2 and all(type(v) is int for v in value):
        return value[0], value[1]
    return None


# ------------------------------------------------------------------------------------------------ the reader
class TallyReader:
    adapter: str = ADAPTER
    version: str = "1.0.0"
    panel: tuple[str, ...] = (WINDOW_DAYS, WHOLE_DAYS, MONTHS_PER_EXPORT)

    def job(self, asking: Asking) -> pb.Job:
        today = asking.now.astimezone(UTC).date()
        books = Books.of(asking.settings, today)
        known = Known.of(asking.state, books)
        two_years = _two_years(today, books)
        unless: Ids | None = None
        if known is None:
            days = [(books.from_day, two_years[1])]
        else:
            if asking.now - known.whole_at >= timedelta(days=asking.panel[WHOLE_DAYS]):
                days, unless = [two_years], known.whole_ids
            else:
                first = max(today - timedelta(days=asking.panel[WINDOW_DAYS]) - DAY, books.from_day)
                days, unless = [(first, month_end(today + DAY))], known.ids
            more = list(known.owed)
            if books.from_day < known.since:
                more.append((books.from_day, known.since - DAY))
            if more:
                days, unless = [*days, *more], None
        export = pb.ExportTally(
            company=pb.TallyCompanyRef(guid=books.guid, name=books.name),
            masters=[master for master, _ in MASTERS],
            day_book=[pb.DateRange(first_day=a.isoformat(), last_day=b.isoformat()) for a, b in merged(days)],
            months_per_export=asking.panel[MONTHS_PER_EXPORT],
        )
        if unless is not None:
            export.unless_unchanged.masters, export.unless_unchanged.vouchers = unless
        return pb.Job(export_tally=export)

    def files(self, finished: pb.JobFinished) -> list[BridgeBundle]:
        names = dict(MASTERS)
        members: list[tuple[pb.Part, str]] = []
        for part in finished.parts:
            match part.tally_export.WhichOneof("report"):  # None for a part of another kind
                case "masters" if part.tally_export.masters in names:
                    members.append((part, f"masters-{names[part.tally_export.masters]}.xml"))
                case "day_book":
                    members.append((part, f"vouchers-{part.tally_export.day_book.first_day}.xml"))
                case _:
                    raise ValueError("a part is no export of Tally's")
        came = {name for _, name in members}
        if finished.outcome == pb.JOB_OUTCOME_PARTIAL and "masters-groups.xml" not in came:
            members = [(part, name) for part, name in members if name != "masters-ledgers.xml"]
        if not members:
            return []
        return [BridgeBundle(FILE_NAME, TALLY_BUNDLE, tuple(BridgeFile(p, n) for p, n in members))]

    def remember(self, asking: Asking, asked: pb.Job, finished: pb.JobFinished) -> Mapping[str, Any]:
        today = asking.now.astimezone(UTC).date()
        books = Books.of(asking.settings, today)
        known = Known.of(asking.state, books)
        said = finished.tally_exported
        ids = (
            (said.alteration_ids.masters, said.alteration_ids.vouchers)
            if said.HasField("alteration_ids")
            else None
        )
        partial = finished.outcome == pb.JOB_OUTCOME_PARTIAL
        days = _ranges(asked.export_tally.day_book)
        owed: list[Days] = []
        if (
            partial
        ):  # a month without vouchers has no part either: it is asked for once more, and has none again
            ids = None
            came = [p.tally_export.day_book for p in finished.parts if p.tally_export.HasField("day_book")]
            owed = lacking(days, _ranges(came))
        whole = not lacking([_two_years(today, books)], days)
        return Known(
            ids=ids,
            whole_ids=ids if known is None or whole else known.whole_ids,
            whole_at=asking.now if known is None or whole else known.whole_at,
            since=books.from_day if known is None else min(known.since, books.from_day),
            owed=owed,
        ).state(books)


def _two_years(today: date, books: Books) -> Days:
    """The previous and the current financial year, from the owner's first day on."""
    first, last = year_of(today + DAY, books.year_starts)
    return min(max(years_back(first, 1), books.from_day), last), last

"""vCard and iCalendar files (P1-T7c, ADR-0032): one table per kind of block, every property a column, parameters
kept with their values, nothing dropped."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from parse_worker.contracts import NO_TABLES_FOUND, STRUCTURE_TOO_COMPLEX, SniffResult
from parse_worker.formats import ParseError, ParseSource, default_registry
from parse_worker.formats.base import SOURCE_LOCATOR as LOC
from parse_worker.formats.contacts import ContactsParser, content_line, logical_lines
from parse_worker.pipeline import route_decision
from parse_worker.sniff import MIME, BytesSource, sniff
from parse_worker.testing import snapshot


def card_file(*lines: str, end: str = "\r\n") -> bytes:
    return "".join(line + end for line in lines).encode("utf-8")


def parse(tmp_path: Path, data: bytes, fmt: str = "vcard", **kw: Any) -> list[dict[str, Any]]:
    path = tmp_path / ("cards.vcf" if fmt == "vcard" else "calendar.ics")
    path.write_bytes(data)
    return snapshot(ContactsParser(**kw).parse(ParseSource(path, SniffResult(fmt, MIME[fmt], fmt[:3], None))))


def by_name(tables: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {t["name"]: t for t in tables}


def rows(table: dict[str, Any]) -> list[dict[str, Any]]:
    return [{k: v for k, v in r.items() if v is not None} for r in table["rows"]]


def fails(tmp_path: Path, data: bytes, fmt: str = "vcard", **kw: Any) -> ParseError:
    with pytest.raises(ParseError) as caught:
        parse(tmp_path, data, fmt, **kw)
    return caught.value


CARDS = card_file(
    "BEGIN:VCARD",
    "VERSION:3.0",
    "FN:Asha Rao",
    "N:Rao;Asha;;;",
    "ORG:Rao Traders\\, Pune",
    "TEL;TYPE=work,voice:+91 80 1234 5678",
    "TEL;TYPE=cell:+91 98450 00000",
    "EMAIL;TYPE=INTERNET:asha@example.in",
    "NOTE:Pays on the 5th\\nCall before noon",
    "END:VCARD",
    "",
    "BEGIN:VCARD",
    "VERSION:3.0",
    "FN:Ravi Kumar",
    "item1.EMAIL:ravi@example.in",
    "ADR;TYPE=work:;;12 MG Road;Bengaluru;KA;560001;India",
    "END:VCARD",
)


def test_each_contact_is_a_row_and_each_property_a_column(tmp_path: Path) -> None:
    (table,) = parse(tmp_path, CARDS)
    assert table["name"] == "contacts"
    assert table["locator"] == {"path": "VCARD"}
    assert table["original_columns"] == ["version", "fn", "n", "org", "tel", "email", "note", "adr"]
    assert table["warnings"] == []
    first, second = rows(table)
    assert first == {
        "version": "3.0",
        "fn": "Asha Rao",
        "n": "Rao;Asha;;;",
        "org": "Rao Traders, Pune",
        "tel": "[TYPE=work,voice] +91 80 1234 5678\n[TYPE=cell] +91 98450 00000",
        "email": "[TYPE=INTERNET] asha@example.in",
        "note": "Pays on the 5th\nCall before noon",
        LOC: "line=1",
    }
    assert second["email"] == "ravi@example.in"  # the group prefix (item1.) is not part of the name
    assert second["adr"] == "[TYPE=work] ;;12 MG Road;Bengaluru;KA;560001;India"
    assert second[LOC] == "line=12"


def test_folded_lines_are_unfolded_and_located_at_their_first_line(tmp_path: Path) -> None:
    data = card_file("BEGIN:VCARD", "FN:Asha", "NOTE:a long note that", "  goes on", "\tand on", "END:VCARD")
    (table,) = parse(tmp_path, data)
    assert rows(table) == [{"fn": "Asha", "note": "a long note that goes onand on", LOC: "line=1"}]


def test_vcard_2_1_quoted_printable_is_decoded_with_its_charset(tmp_path: Path) -> None:
    data = (
        b"BEGIN:VCARD\r\nVERSION:2.1\r\n"
        b"N;CHARSET=ISO-8859-1;ENCODING=QUOTED-PRINTABLE:M=FCller;J=FCrgen\r\n"
        b"NOTE;ENCODING=QUOTED-PRINTABLE:first line=0D=0A=\r\nsecond line\r\n"
        b"TEL;WORK;QUOTED-PRINTABLE:=2B49 30 1234\r\n"
        b"PHOTO;ENCODING=BASE64;TYPE=JPEG:/9j/4AAQ\\nSkZJRg==\r\n"
        b"END:VCARD\r\n"
    )
    (table,) = parse(tmp_path, data)
    (row,) = rows(table)
    assert row["n"] == "Müller;Jürgen"  # ENCODING and CHARSET are applied, not kept
    assert row["note"] == "first line\r\nsecond line"  # a soft line break joins the next line
    assert row["tel"] == "[WORK] +49 30 1234"
    assert row["photo"] == "[TYPE=JPEG] /9j/4AAQ\\nSkZJRg=="  # binary values stay as written


def test_a_quoted_parameter_may_hold_colons_and_semicolons() -> None:
    prop = content_line('ATTENDEE;CN="Rao; Asha";ROLE=CHAIR:mailto:asha@example.in')
    assert prop is not None
    assert (prop.name, prop.value) == ("ATTENDEE", "mailto:asha@example.in")
    assert prop.shown() == '[CN="Rao; Asha";ROLE=CHAIR] mailto:asha@example.in'
    assert content_line("no colon here") is None
    assert content_line("bad name:x") is None
    assert content_line("X-FLAG;NOVALUE:1") is not None


def test_logical_lines_joins_continuations() -> None:
    lines = iter([(1, "A:1"), (2, " 2"), (3, "B;QUOTED-PRINTABLE:x="), (4, "y"), (5, "C:3")])
    assert list(logical_lines(lines)) == [(1, "A:12"), (3, "B;QUOTED-PRINTABLE:xy"), (5, "C:3")]


CALENDAR = card_file(
    "BEGIN:VCALENDAR",
    "VERSION:2.0",
    "PRODID:-//Example//Books//EN",
    "X-WR-CALNAME:Payments",
    "BEGIN:VTIMEZONE",
    "TZID:Asia/Kolkata",
    "BEGIN:STANDARD",
    "DTSTART:19700101T000000",
    "TZOFFSETFROM:+0530",
    "TZOFFSETTO:+0530",
    "END:STANDARD",
    "END:VTIMEZONE",
    "BEGIN:VEVENT",
    "UID:1@example.in",
    "DTSTART;TZID=Asia/Kolkata:20261205T100000",
    "SUMMARY:GST filing",
    "ATTENDEE;CN=Asha:mailto:asha@example.in",
    "ATTENDEE;CN=Ravi:mailto:ravi@example.in",
    "BEGIN:VALARM",
    "ACTION:DISPLAY",
    "TRIGGER:-PT15M",
    "END:VALARM",
    "END:VEVENT",
    "BEGIN:VTODO",
    "UID:2@example.in",
    "SUMMARY:Send invoices",
    "BEGIN:VALARM",
    "ACTION:AUDIO",
    "TRIGGER:-PT1H",
    "END:VALARM",
    "END:VTODO",
    "END:VCALENDAR",
)


def test_calendar_blocks_are_tables_linked_to_their_parent_rows(tmp_path: Path) -> None:
    tables = by_name(parse(tmp_path, CALENDAR, "icalendar"))
    assert list(tables) == [
        "calendars",
        "time zones",
        "standard time",
        "events",
        "alarms",
        "tasks",
        "alarms (2)",
    ]
    assert rows(tables["calendars"]) == [
        {
            "version": "2.0",
            "prodid": "-//Example//Books//EN",
            "x-wr-calname": "Payments",
            LOC: "line=1",
        }
    ]
    (event,) = rows(tables["events"])
    assert event["_parent_row"] == "1"
    assert event["dtstart"] == "[TZID=Asia/Kolkata] 20261205T100000"
    assert event["attendee"] == "[CN=Asha] mailto:asha@example.in\n[CN=Ravi] mailto:ravi@example.in"
    assert tables["events"]["locator"] == {"path": "VCALENDAR/VEVENT", "parent": "calendars"}
    # An alarm in an event and an alarm in a task are separate tables: each points at its own parent.
    assert tables["alarms"]["locator"] == {"path": "VCALENDAR/VEVENT/VALARM", "parent": "events"}
    assert tables["alarms (2)"]["locator"] == {"path": "VCALENDAR/VTODO/VALARM", "parent": "tasks"}
    assert rows(tables["alarms (2)"]) == [
        {"_parent_row": "1", "action": "AUDIO", "trigger": "-PT1H", LOC: "line=27"}
    ]
    assert rows(tables["standard time"])[0]["tzoffsetto"] == "+0530"


def test_lines_outside_the_blocks_are_quarantined_not_dropped(tmp_path: Path) -> None:
    data = card_file(
        "VERSION:3.0",
        "BEGIN:VCARD",
        "FN:Asha",
        "this is not a content line",
        "END:VCARD",
        "END:VEVENT",
        "",
    )
    tables = by_name(parse(tmp_path, data))
    assert list(tables) == ["contacts", "quarantined rows"]
    assert rows(tables["quarantined rows"]) == [
        {"reason": "outside_any_block", "line": "VERSION:3.0", LOC: "line=1"},
        {"reason": "not_a_content_line", "line": "this is not a content line", LOC: "line=4"},
        {"reason": "end_without_begin", "line": "END:VEVENT", LOC: "line=6"},
    ]
    assert tables["contacts"]["warnings"] == [
        "3 line(s) are outside the blocks; they are kept in quarantined rows"
    ]


def test_blocks_left_open_are_kept_with_a_warning(tmp_path: Path) -> None:
    data = card_file("BEGIN:VCALENDAR", "BEGIN:VEVENT", "SUMMARY:a", "END:VCALENDAR", "BEGIN:VCARD", "FN:b")
    tables = by_name(parse(tmp_path, data, "icalendar"))
    # The event the file forgot to close ends with its calendar; the calendar has no property, so no table.
    assert list(tables) == ["events", "contacts"]
    assert rows(tables["events"]) == [{"summary": "a", LOC: "line=2"}]
    assert rows(tables["contacts"]) == [{"fn": "b", LOC: "line=5"}]
    assert tables["events"]["warnings"] == ["1 block(s) are not closed at the end of the file; they are kept"]


def test_a_block_of_an_unknown_kind_is_named_after_itself(tmp_path: Path) -> None:
    data = card_file("BEGIN:VCALENDAR", "BEGIN:X-SPECIAL", "A:1", "END:X-SPECIAL", "END:VCALENDAR")
    tables = by_name(parse(tmp_path, data, "icalendar"))
    assert list(tables) == ["x-special"]  # a block without a property (the calendar) has no column to show
    assert rows(tables["x-special"]) == [{"a": "1", LOC: "line=2"}]


def test_a_file_without_blocks_has_no_tables(tmp_path: Path) -> None:
    assert fails(tmp_path, card_file("VERSION:3.0", "FN:nobody")).reason == NO_TABLES_FOUND


def test_nesting_is_limited(tmp_path: Path) -> None:
    data = card_file(*(["BEGIN:VCARD"] * 17))
    assert fails(tmp_path, data).reason == STRUCTURE_TOO_COMPLEX


def test_undecodable_bytes_are_replaced_and_counted(tmp_path: Path) -> None:
    data = b"BEGIN:VCARD\r\nFN:Asha \xff\xfe Rao\r\nEND:VCARD\r\n"
    path = tmp_path / "cards.vcf"
    path.write_bytes(data)
    (table,) = snapshot(
        ContactsParser().parse(ParseSource(path, SniffResult("vcard", MIME["vcard"], "vcf", "utf-8")))
    )
    assert rows(table)[0]["fn"] == "Asha �� Rao"
    assert any("encoding" in w for w in table["warnings"])


@pytest.mark.parametrize(("data", "fmt"), [(CARDS, "vcard"), (CALENDAR, "icalendar")])
def test_contacts_and_calendars_route_to_this_parser(data: bytes, fmt: str) -> None:
    sniffed = sniff(BytesSource(data))
    assert sniffed.format == fmt
    assert route_decision(sniffed, default_registry()).parser == "contacts"

"""vCard (``.vcf``) and iCalendar (``.ics``) files (P1-T7c, SPEC §5.7 "Contacts / calendar", ADR-0032).

Both are text in content lines (vCard 2.1, 3.0 and 4.0, RFC 6350; iCalendar, RFC 5545): ``NAME;PARAM=value:value``
inside ``BEGIN:``/``END:`` blocks, a long line folded onto lines that start with a space or a tab.

* **Tables:** every block is a row of the table its kind names: ``contacts`` (``VCARD``), ``calendars``
  (``VCALENDAR``), ``events`` (``VEVENT``), ``tasks`` (``VTODO``), ``journal entries``, ``free/busy``,
  ``time zones`` with their ``standard time`` and ``daylight time`` rules, ``alarms``; another kind is named after
  itself, in lowercase. A block inside another (an event in its calendar, an alarm in its event) names its parent's
  row in ``_parent_row``.
* **Columns:** one per property, its name in lowercase, in the order first seen (``fn``, ``email``, ``tel``,
  ``dtstart``, ``summary``, ``x-wr-calname``, …). A property given more than once in a block (two telephone numbers,
  many attendees) keeps every value, one per line, in order.
* **Values** as received (plan D8): dates, times and numbers as written; parameters stay with the value they qualify,
  in front of it: ``TEL;TYPE=work,voice:+91 80 1234 5678`` → ``[TYPE=work,voice] +91 80 1234 5678``,
  ``DTSTART;TZID=Asia/Kolkata:20261205T100000`` → ``[TZID=Asia/Kolkata] 20261205T100000``. What only says how the
  value is written is applied, not kept: unfolding, the text escapes (``\\n``, ``\\,``, ``\\;``, ``\\\\``), vCard 2.1
  quoted-printable (``ENCODING=QUOTED-PRINTABLE``, ``CHARSET=…``). Binary values (a contact's ``PHOTO``) stay as
  written, base64 included.
* **Nothing is dropped:** a line outside every block, an ``END`` that closes nothing and a line that is no content
  line go to ``quarantined rows`` and are counted; a block the file never closes is kept, with a warning.

Rows locate as ``line=17``, their ``BEGIN`` line.
"""

from __future__ import annotations

import codecs
import io
import quopri
import re
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

from parse_worker.contracts import NO_TABLES_FOUND, STRUCTURE_TOO_COMPLEX, SniffResult
from parse_worker.formats.base import ExtractedTable, ParseError, ParseSource, row_locator
from parse_worker.formats.structured import MAX_COLUMNS, MAX_TABLES, QUARANTINE, Sink, _Row
from parse_worker.formats.textio import (
    file_encoding,
    numbered_lines,
    open_text,
    reset_undecodable,
    undecodable_warning,
)

TABLES = {
    "VCARD": "contacts",
    "VCALENDAR": "calendars",
    "VEVENT": "events",
    "VTODO": "tasks",
    "VJOURNAL": "journal entries",
    "VFREEBUSY": "free/busy",
    "VTIMEZONE": "time zones",
    "STANDARD": "standard time",
    "DAYLIGHT": "daylight time",
    "VALARM": "alarms",
}
WHAT = {"vcard": "the vCard file", "icalendar": "the iCalendar file"}
MAX_NESTING = 16  # VCALENDAR > VTIMEZONE > STANDARD is three; real files never come near
APPLIED = frozenset(
    {"ENCODING", "CHARSET"}
)  # parameters that say how the value is written, not what it means
# NAME, or group.NAME, then ;PARAM=value (quoted values may hold : and ;), then :value.
_LINE = re.compile(r'^(?:[A-Za-z0-9-]+\.)?([A-Za-z0-9-]+)((?:;[^:;"]*(?:"[^"]*"[^:;"]*)*)*):(.*)$', re.DOTALL)
_PARAM = re.compile(r';([^=;:"]+)(?:=((?:"[^"]*"|[^;:"])*))?')
_ESCAPE = re.compile(r"\\([nN,;\\])")


def unescape(value: str) -> str:
    return _ESCAPE.sub(lambda m: "\n" if m.group(1) in "nN" else m.group(1), value)


def decode_qp(value: str, charset: str | None) -> str:
    raw = quopri.decodestring(value.encode("ascii", "replace"))
    try:
        codec = codecs.lookup(charset or "utf-8").name
    except LookupError:
        codec = "utf-8"
    return raw.decode(codec, errors="replace")


@dataclass(frozen=True)
class Property:
    name: str
    params: list[tuple[str, str | None]]
    value: str

    def shown(self) -> str:
        """The value with the parameters that qualify it in front of it."""
        kept = [p if v is None else f"{p}={v}" for p, v in self.params if p.upper() not in APPLIED]
        return f"[{';'.join(kept)}] {self.value}" if kept else self.value


def content_line(text: str) -> Property | None:
    """One unfolded content line, or ``None`` when it is not one."""
    found = _LINE.match(text)
    if found is None:
        return None
    name, params_text, value = found.group(1).upper(), found.group(2), found.group(3)
    params = [(p.strip(), v) for p, v in _PARAM.findall(params_text)] if params_text else []
    params = [(p, v if v != "" else None) for p, v in params]
    upper = {p.upper(): (v or "") for p, v in params}
    if upper.get("ENCODING", "").upper() == "QUOTED-PRINTABLE" or "QUOTED-PRINTABLE" in upper:
        value = decode_qp(value, upper.get("CHARSET") or None)
        params = [(p, v) for p, v in params if p.upper() != "QUOTED-PRINTABLE"]
    elif upper.get("ENCODING", "").upper() not in ("B", "BASE64"):
        value = unescape(value)
    return Property(name, params, value)


def logical_lines(lines: Iterator[tuple[int, str]]) -> Iterator[tuple[int, str]]:
    """Unfold: a line starting with a space or a tab continues the one before; so does the line after a vCard 2.1
    quoted-printable line ending in ``=`` (a soft line break)."""
    first, parts = 0, []  # type: ignore[var-annotated]
    soft = False
    for number, line in lines:
        if parts and (soft or line[:1] in (" ", "\t")):
            parts.append(line if soft else line[1:])
        else:
            if parts:
                yield first, "".join(parts)
            first, parts = number, [line]
        joined_tail = parts[-1]
        soft = joined_tail.endswith("=") and "QUOTED-PRINTABLE" in parts[0].split(":", 1)[0].upper()
        if soft:
            parts[-1] = joined_tail[:-1]
    if parts:
        yield first, "".join(parts)


@dataclass
class _Open:
    kind: str
    row: _Row
    values: dict[str, list[str]] = field(default_factory=dict)


class _Reader:
    def __init__(self, sink: Sink) -> None:
        self.sink = sink
        self.stack: list[_Open] = []
        self.blocks = 0
        self.stray = 0

    def quarantine(self, number: int, reason: str, text: str) -> None:
        self.stray += 1
        table = self.sink.table(("quarantine",), QUARANTINE, "", None, last=True)
        row = self.sink.open_row(table, None, number, "")
        self.sink.set(row, "reason", reason)
        self.sink.set(row, "line", text)
        self.sink.close_row(row)

    def begin(self, number: int, kind: str) -> None:
        if len(self.stack) >= MAX_NESTING:
            raise ParseError(STRUCTURE_TOO_COMPLEX, f"blocks nested more than {MAX_NESTING} deep")
        parent = self.stack[-1] if self.stack else None
        name = TABLES.get(kind, kind.lower() or "blocks")
        kinds = (*(o.kind for o in self.stack), kind)
        path = "/".join(kinds)
        # One table per place in the tree: an alarm in an event and an alarm in a task point at different parents.
        table = self.sink.table(kinds, name, path, parent.row.table if parent else None)
        row = self.sink.open_row(table, parent.row if parent else None, number, path)
        self.stack.append(_Open(kind, row))
        self.blocks += 1

    def end(self) -> None:
        block = self.stack.pop()
        for column, values in block.values.items():
            self.sink.set(block.row, column, "\n".join(values))
        self.sink.close_row(block.row)

    def line(self, number: int, text: str) -> None:
        if not text.strip():
            return
        prop = content_line(text)
        if prop is None:
            self.quarantine(number, "not_a_content_line", text)
            return
        if prop.name == "BEGIN":
            self.begin(number, prop.value.strip().upper())
        elif prop.name == "END":
            kind = prop.value.strip().upper()
            if not any(o.kind == kind for o in self.stack):
                self.quarantine(number, "end_without_begin", text)
                return
            while self.stack[-1].kind != kind:  # an inner block the file forgot to close ends with its parent
                self.end()
            self.end()
        elif not self.stack:
            self.quarantine(number, "outside_any_block", text)
        else:
            self.stack[-1].values.setdefault(prop.name.lower(), []).append(prop.shown())

    def finish(self) -> list[str]:
        unclosed = len(self.stack)
        while self.stack:
            self.end()
        warnings = []
        if unclosed:
            warnings.append(f"{unclosed} block(s) are not closed at the end of the file; they are kept")
        if self.stray:
            warnings.append(
                f"{self.stray:,} line(s) are outside the blocks; they are kept in quarantined rows"
            )
        return warnings


def read_cards(text: io.TextIOBase, sink: Sink, what: str) -> int:
    """Every block of a vCard or iCalendar file into the sink; returns how many blocks there were."""
    reader = _Reader(sink)
    for number, line in logical_lines(numbered_lines(text, what)):
        reader.line(number, line)
    sink.warnings.extend(reader.finish())
    return reader.blocks


def line_locator(line: int, _path: str) -> str:
    return row_locator(line=line)


@dataclass
class ContactsParser:
    name: str = "contacts"
    version: str = "1"
    formats: frozenset[str] = frozenset({"vcard", "icalendar"})
    max_tables: int = MAX_TABLES
    max_columns: int = MAX_COLUMNS

    def detect(self, sniff: SniffResult) -> float:
        return 0.9 if sniff.format in self.formats else 0.0

    def parse(self, source: ParseSource) -> Iterator[ExtractedTable]:
        fmt, path = source.sniff.format, source.path
        what = WHAT.get(fmt, "the file")
        with tempfile.TemporaryDirectory(dir=path.parent, prefix="contacts-") as work:
            sink = Sink(Path(work), max_tables=self.max_tables, max_columns=self.max_columns)
            reset_undecodable()
            with path.open("rb") as raw:
                blocks = read_cards(open_text(raw, file_encoding(path, source.sniff.encoding)), sink, what)
            if not blocks:
                raise ParseError(NO_TABLES_FOUND, f"{what} holds no cards or calendar entries")
            warning = undecodable_warning("the file's encoding")
            if warning:
                sink.warnings.append(warning)
            yield from sink.extracted(line_locator)


__all__ = ["ContactsParser", "content_line", "logical_lines", "read_cards"]

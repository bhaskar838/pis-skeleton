"""SWIFT MT940 customer statements (P1-T6c, ADR-0027): statements and their statement lines.

An MT940 file holds one or more messages, with or without the SWIFT blocks around them (``{1:…}{2:O940…}{4:`` …
``-}``); bank exports often leave the blocks out and separate messages with a ``-`` line. A message is a run of
fields: ``:20:`` reference, ``:25:`` account, ``:28C:`` statement number, ``:60F:`` opening balance, then a
``:61:`` statement line (with an optional ``:86:`` information field) per transaction, ``:62F:`` closing balance,
``:64:`` available balance and an optional ``:86:`` for the whole statement. A line that does not start a field
continues the one before it.

* **Tables:** ``statements`` (one row per message) and ``transactions`` (one per ``:61:``; ``_parent_row`` is its
  statement).
* **Columns** are SWIFT's field names: ``transaction reference``, ``account``, ``statement number``,
  ``opening balance mark`` / ``date`` / ``currency`` / ``amount`` (``intermediate opening balance …`` for
  ``:60M:``), ``closing balance …``, ``closing available balance …``, ``forward available balance …``,
  ``information``; a statement line splits into ``value date``, ``entry date``, ``mark`` (C, D, RC, RD),
  ``funds code``, ``amount``, ``transaction type``, ``reference``, ``bank reference``, ``supplementary details`` and
  its ``information``. Another field is ``tag XX``. SWIFT blocks are ``basic header``, ``application header``,
  ``user header`` and ``trailer``; lines before a message's first field are its ``preamble``.
* **Values** as received (plan D8): ``240401``, ``1250,00``; the parts of a field are cut from it, never converted.
  A statement line or balance that does not have SWIFT's layout is kept whole (``statement line``,
  ``opening balance``) and counted.

Rows locate as ``line=17``, the line where the message or the statement line starts.
"""

from __future__ import annotations

import io
import re
from dataclasses import dataclass, field

from parse_worker.formats.structured import Sink, _Row, _Table
from parse_worker.formats.textio import numbered_lines

FIELD = re.compile(r"^:(\d{2}[A-Z]?):(.*)$", re.S)
BLOCK = re.compile(r"^\{([1235]):((?:[^{}]|\{[^{}]*\})*)\}")
STATEMENT_LINE = re.compile(
    r"^(?P<value_date>\d{6})(?P<entry_date>\d{4})?(?P<mark>R?[CD])(?P<funds_code>[A-Z])?"
    r"(?P<amount>\d[\d,]*)(?P<type>[A-Z][A-Z0-9]{3})(?P<reference>.*?)(?://(?P<bank_reference>.*))?$"
)
LINE_PARTS = {
    "value_date": "value date",
    "entry_date": "entry date",
    "mark": "mark",
    "funds_code": "funds code",
    "amount": "amount",
    "type": "transaction type",
    "reference": "reference",
    "bank_reference": "bank reference",
}
BALANCE = re.compile(r"^(?P<mark>[CD])(?P<date>\d{6})(?P<currency>[A-Z]{3})(?P<amount>\d[\d,]*)$")
BALANCES = {
    "60F": "opening balance",
    "60M": "intermediate opening balance",
    "62F": "closing balance",
    "62M": "intermediate closing balance",
    "64": "closing available balance",
    "65": "forward available balance",
}
NAMES = {
    "20": "transaction reference",
    "21": "related reference",
    "25": "account",
    "25P": "account",
    "28": "statement number",
    "28C": "statement number",
    "86": "information",
}
BLOCKS = {"1": "basic header", "2": "application header", "3": "user header", "5": "trailer"}


def _add(values: dict[str, str], column: str, value: str) -> None:
    if not value.strip():
        return
    old = values.get(column)
    values[column] = value if old is None else f"{old}\n{value}"


@dataclass
class _Open:
    """A statement or statement line being read: its row is open, its values are written when it ends."""

    row: _Row
    values: dict[str, str] = field(default_factory=dict)
    fields: int = 0  # fields read into it (SWIFT blocks and the preamble are not fields)


class _Reader:
    def __init__(self, sink: Sink) -> None:
        self.sink = sink
        self.statements: _Table = sink.table(("statements",), "statements", ":20:", None)
        self.lines: _Table = sink.table(("transactions",), "transactions", ":20:/:61:", self.statements)
        self.statement: _Open | None = None
        self.transaction: _Open | None = None
        self.ended = (
            True  # the last message's fields are over (``-}`` or ``-``): the next field starts a message
        )
        self.tag: str | None = None  # the field being read
        self.number = 0  # its first line
        self.value: list[str] = []
        self.preamble: list[tuple[int, str]] = []
        self.records = 0
        self.unreadable = 0

    # -------------------------------------------------------------------------------------------- lines
    def line(self, number: int, text: str) -> None:
        rest = text
        while rest.startswith("{"):
            if rest.startswith("{4:"):  # the fields follow
                self.end_field()
                self.begin(number)
                rest = rest[3:]
                continue
            match = BLOCK.match(rest)
            if match is None:
                break
            self.end_field()
            kind = match.group(1)
            # a trailer belongs to the message that just ended
            statement = self.statement if kind == "5" and self.statement is not None else self.begin(number)
            _add(statement.values, BLOCKS[kind], match.group(2))
            rest = rest[match.end() :]
        if not rest.strip():
            return
        stripped = rest.strip()
        if stripped in ("-", "-}") or stripped.startswith("-}"):
            self.end_field()
            self.ended = True
            if stripped.startswith("-}") and len(stripped) > 2:
                self.line(number, stripped[2:])
            return
        match = FIELD.match(rest)
        if match is not None:
            self.end_field()
            if match.group(1) == "20" and self.statement is not None and self.statement.fields:
                self.ended = True  # a new reference: the next message, with no ``-`` line between them
            self.tag, self.number, self.value = match.group(1), number, [match.group(2)]
            return
        if self.tag is not None:
            self.value.append(rest)  # a continuation line
        else:
            self.preamble.append((number, rest))

    def begin(self, number: int) -> _Open:
        """The open statement; a new one when there is none or the last message is over (it is closed first)."""
        if self.statement is not None and not self.ended:
            return self.statement
        self.close_statement()
        statement = self.statement = _Open(self.sink.open_row(self.statements, None, number, ""))
        self.ended = False
        for _, text in self.preamble:
            _add(statement.values, "preamble", text)
        self.preamble = []
        return statement

    # ------------------------------------------------------------------------------------------- fields
    def end_field(self) -> None:
        tag, value = self.tag, "\n".join(self.value)
        self.tag, self.value = None, []
        if tag is None:
            return
        statement = self.begin(self.number)
        statement.fields += 1
        if tag == "61":
            self.close_transaction()
            self.transaction = _Open(self.sink.open_row(self.lines, statement.row, self.number, ""))
            self.statement_line(self.transaction.values, value)
            return
        if tag == "86" and self.transaction is not None:
            _add(self.transaction.values, "information", value)
            return
        self.close_transaction()
        if tag in BALANCES:
            self.balance(statement.values, BALANCES[tag], value)
        else:
            _add(statement.values, NAMES.get(tag, f"tag {tag}"), value)

    def statement_line(self, values: dict[str, str], value: str) -> None:
        first, _, details = value.partition("\n")
        match = STATEMENT_LINE.match(first)
        if match is None:
            self.unreadable += 1
            _add(values, "statement line", value)
            return
        for part, column in LINE_PARTS.items():
            text = match.group(part)
            if text:
                _add(values, column, text)
        _add(values, "supplementary details", details)

    def balance(self, values: dict[str, str], name: str, value: str) -> None:
        match = BALANCE.match(value.strip())
        if match is None:
            self.unreadable += 1
            _add(values, name, value)
            return
        for part in ("mark", "date", "currency", "amount"):
            _add(values, f"{name} {part}", match.group(part))

    # ------------------------------------------------------------------------------------------ closing
    def close_transaction(self) -> None:
        self.close(self.transaction)
        self.transaction = None

    def close_statement(self) -> None:
        self.close_transaction()
        self.close(self.statement)
        self.statement = None

    def close(self, item: _Open | None) -> None:
        if item is None:
            return
        for column, value in item.values.items():
            self.sink.set(item.row, column, value)
        self.sink.close_row(item.row)
        self.records += 1

    def finish(self) -> list[str]:
        self.end_field()
        self.close_statement()
        warnings = []
        if self.unreadable:
            warnings.append(
                f"{self.unreadable:,} statement lines or balances do not have SWIFT's layout; they are kept whole"
            )
        if self.preamble:
            warnings.append(f"{len(self.preamble):,} lines after the last statement are not read")
        return warnings


def read_mt940(text: io.TextIOBase, sink: Sink) -> int:
    """Every statement and statement line of the file into the sink; returns how many rows there were."""
    reader = _Reader(sink)
    for number, line in numbered_lines(text, "the MT940 file"):
        reader.line(number, line)
    sink.warnings.extend(reader.finish())
    return reader.records


__all__ = ["read_mt940"]

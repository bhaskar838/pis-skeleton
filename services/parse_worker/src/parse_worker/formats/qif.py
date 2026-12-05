"""Quicken Interchange Format (QIF) files (P1-T6c, ADR-0027): accounts, transactions and their splits, lists.

A QIF file is text in blocks. A header line names what follows (``!Type:Bank``, ``!Type:CCard``, ``!Type:Invst``,
``!Type:Cat``, ``!Account``, …); each record is a run of lines that start with a one-letter field code
(``D`` date, ``T`` amount, ``P`` payee, …) and ends with a ``^`` line.

* **Tables:** ``transactions`` (Bank, Cash, CCard, Oth A, Oth L and Invoice blocks; ``_type`` keeps the block's type
  as written), ``transaction splits`` (``S``/``E``/``$``/``%`` lines; ``_parent_row`` is their transaction),
  ``investment transactions`` (Invst), ``memorized transactions`` (and their splits), ``accounts`` (``!Account``),
  ``categories``, ``classes``, ``securities`` and ``prices``; another type is named after itself, in lowercase.
* **Columns** are the field codes' names in the QIF specification: ``date``, ``amount``, ``payee``, ``memo``,
  ``number``, ``cleared``, ``category``, ``address`` (its lines one per line), … A field code means different things
  in different blocks (``N`` is the cheque number in a bank block and the action in an investment block), so each
  block type has its own names; a code the specification does not name is ``field X``.
* **Accounts:** after an ``!Account`` record (outside an ``!Option:AutoSwitch`` account list), the transactions that
  follow belong to it: their ``_parent_row`` is its row in ``accounts``.
* **Values** as received (plan D8): ``1/ 2'24``, ``-1,250.00``; an empty field is null, except a flag (a category's
  ``I``, ``E`` and ``T``, a transaction's ``F``), which says yes by being there: its value is its letter.
* **Nothing is dropped:** a record before any header goes to ``quarantined rows`` (its line as text) and is counted.

Rows locate as ``line=17``, the record's first line.
"""

from __future__ import annotations

import csv
import io
from collections.abc import Iterator
from dataclasses import dataclass, field

from parse_worker.formats.structured import QUARANTINE, Sink, _Row, _Table
from parse_worker.formats.textio import numbered_lines

BANK = {
    "D": "date",
    "T": "amount",
    "U": "amount (U)",
    "C": "cleared",
    "N": "number",
    "P": "payee",
    "M": "memo",
    "A": "address",
    "L": "category",
    "F": "reimbursable",
}
SPLIT = {"S": "category", "E": "memo", "$": "amount", "%": "percent"}
INVESTMENT = {
    "D": "date",
    "N": "action",
    "Y": "security",
    "I": "price",
    "Q": "quantity",
    "T": "amount",
    "U": "amount (U)",
    "C": "cleared",
    "P": "description",
    "M": "memo",
    "O": "commission",
    "L": "transfer account",
    "$": "transfer amount",
}
MEMORIZED = {
    **BANK,
    "K": "memorized type",
    "1": "amortization first payment date",
    "2": "amortization total years",
    "3": "amortization payments made",
    "4": "amortization periods per year",
    "5": "amortization interest rate",
    "6": "amortization current balance",
    "7": "amortization original loan amount",
}
ACCOUNT = {
    "N": "name",
    "T": "type",
    "D": "description",
    "L": "credit limit",
    "/": "balance date",
    "$": "balance",
}
CATEGORY = {
    "N": "name",
    "D": "description",
    "T": "tax related",
    "I": "income category",
    "E": "expense category",
    "B": "budget amount",
    "R": "tax schedule",
}
CLASS = {"N": "name", "D": "description"}
SECURITY = {"N": "name", "S": "symbol", "T": "type", "G": "goal"}
PRICE_COLUMNS = ("symbol", "price", "date")


@dataclass(frozen=True)
class Block:
    """What a header line announces: the table its records go to and how their fields are named."""

    table: str
    path: str  # the table's locator path
    names: dict[str, str]
    splits: str | None = None  # the splits table, for blocks whose records have splits
    in_account: bool = False  # rows hang from the current account
    typed: bool = False  # rows keep the block's type in ``_type``
    prices: bool = False  # each line is a price (``"IBM",12.5,"1/2/24"``), not a field
    flags: frozenset[str] = frozenset()  # codes written without a value: their letter is the value


TRANSACTIONS = Block(
    "transactions", "!Type", BANK, "transaction splits", in_account=True, typed=True, flags=frozenset("F")
)
BLOCKS = {
    "bank": TRANSACTIONS,
    "cash": TRANSACTIONS,
    "ccard": TRANSACTIONS,
    "oth a": TRANSACTIONS,
    "oth l": TRANSACTIONS,
    "invoice": TRANSACTIONS,
    "invst": Block("investment transactions", "!Type:Invst", INVESTMENT, in_account=True),
    "memorized": Block(
        "memorized transactions",
        "!Type:Memorized",
        MEMORIZED,
        "memorized transaction splits",
        flags=frozenset("F"),
    ),
    "cat": Block("categories", "!Type:Cat", CATEGORY, flags=frozenset("IET")),
    "class": Block("classes", "!Type:Class", CLASS),
    "security": Block("securities", "!Type:Security", SECURITY),
    "prices": Block("prices", "!Type:Prices", {}, prices=True),
}
ACCOUNTS = Block("accounts", "!Account", ACCOUNT)


@dataclass
class _Record:
    line: int
    values: dict[str, str] = field(default_factory=dict)
    splits: list[tuple[int, dict[str, str]]] = field(default_factory=list)  # (first line, values)

    @staticmethod
    def add(values: dict[str, str], column: str, value: str) -> None:
        if not value.strip():
            return
        old = values.get(column)
        values[column] = value if old is None else f"{old}\n{value}"

    def split(self, line: int, column: str, value: str, starts: bool) -> None:
        """A split field; ``starts`` (the category line) or a field the current split already has opens a new one."""
        if not self.splits or starts or column in self.splits[-1][1]:
            self.splits.append((line, {}))
        self.add(self.splits[-1][1], column, value)


class _Reader:
    def __init__(self, sink: Sink) -> None:
        self.sink = sink
        self.block: Block | None = None
        self.kind = ""  # the block's type as written (``Bank``)
        self.listing = False  # inside an ``!Option:AutoSwitch`` account list
        self.account: _Row | None = None
        self.record: _Record | None = None
        self.records = 0
        self.homeless = 0
        accounts = sink.table(("accounts",), ACCOUNTS.table, ACCOUNTS.path, None)
        transactions = sink.table(("transactions",), TRANSACTIONS.table, TRANSACTIONS.path, accounts)
        sink.table(("transaction splits",), "transaction splits", "!Type/S", transactions)

    def table(self, block: Block) -> _Table:
        parent = self.sink.tables[("accounts",)] if block.in_account else None
        return self.sink.table((block.table,), block.table, block.path, parent)

    def header(self, text: str) -> None:
        self.finish()
        head = text[1:].strip()
        low = head.lower()
        if low.startswith("type:"):
            self.kind = head[5:].strip()
            kind = self.kind.lower()
            self.block = BLOCKS.get(kind) or Block(kind or "records", f"!Type:{self.kind}", {})
        elif low == "account":
            self.block, self.kind = ACCOUNTS, ""
        elif low == "option:autoswitch":
            self.listing = True
        elif low == "clear:autoswitch":
            self.listing = False
        # other options (``!Option:MDY``) say how to read dates; values stay as written

    def line(self, number: int, text: str) -> None:
        block = self.block
        if block is None:
            self.homeless += 1
            table = self.sink.table(("quarantine",), QUARANTINE, "", None, last=True)
            row = self.sink.open_row(table, None, number, "")
            self.sink.set(row, "line", text)
            self.sink.close_row(row)
            return
        if block.prices:
            self.price(block, number, text)
            return
        if self.record is None:
            self.record = _Record(number)
        code, value = text[0], text[1:]
        if block.splits and code in SPLIT:
            self.record.split(number, SPLIT[code], value, starts=code == "S")
        else:
            if not value.strip() and code in block.flags:
                value = code
            self.record.add(self.record.values, block.names.get(code, f"field {code}"), value)

    def price(self, block: Block, number: int, text: str) -> None:
        fields = next(csv.reader([text]), [])
        row = self.sink.open_row(self.table(block), None, number, "")
        for i, value in enumerate(fields):
            if value.strip():
                self.sink.set(row, PRICE_COLUMNS[i] if i < len(PRICE_COLUMNS) else f"field {i + 1}", value)
        self.sink.close_row(row)
        self.records += 1

    def finish(self) -> None:
        """Write the open record (at ``^``, a header or the end of the file)."""
        record, block = self.record, self.block
        self.record = None
        if record is None or block is None or not (record.values or record.splits):
            return
        table = self.table(block)
        parent = self.account if block.in_account else None
        row = self.sink.open_row(table, parent, record.line, "")
        if block.typed:
            self.sink.set(row, "_type", self.kind)
        for column, value in record.values.items():
            self.sink.set(row, column, value)
        self.sink.close_row(row)
        self.records += 1
        if block is ACCOUNTS and not self.listing:
            self.account = row
        if block.splits:
            splits = self.sink.table((block.splits,), block.splits, f"{block.path}/S", table)
            for line, values in record.splits:
                split = self.sink.open_row(splits, row, line, "")
                for column, value in values.items():
                    self.sink.set(split, column, value)
                self.sink.close_row(split)

    def warnings(self) -> list[str]:
        if not self.homeless:
            return []
        return [
            f"{self.homeless:,} lines come before any header line (!Type:…); they are kept in quarantined rows"
        ]


def read_qif(text: io.TextIOBase, sink: Sink) -> int:
    """Every record of the file into the sink; returns how many there were."""
    reader = _Reader(sink)
    for number, line in _content(text):
        if line.startswith("!"):
            reader.header(line)
        elif line.strip() == "^":
            reader.finish()
        else:
            reader.line(number, line)
    reader.finish()  # a last record without its ``^``
    sink.warnings.extend(reader.warnings())
    return reader.records


def _content(text: io.TextIOBase) -> Iterator[tuple[int, str]]:
    for number, line in numbered_lines(text, "the QIF file"):
        if line.strip():
            yield number, line


__all__ = ["read_qif"]

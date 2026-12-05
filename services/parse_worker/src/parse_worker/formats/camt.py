"""ISO 20022 CAMT.053 bank-to-customer statements (P1-T6c, ADR-0027): statements, balances, entries, details.

A CAMT.053 file (``Document/BkToCstmrStmt``, any ``camt.053.001.xx`` version) holds a group header (``GrpHdr``)
and one or more statements (``Stmt``). A statement has its account, balances (``Bal``) and entries (``Ntry``: one
booked amount each); an entry booked as a batch lists its transactions in ``NtryDtls/TxDtls``.

* **Tables:** ``statements``, ``balances`` and ``transactions`` (the entries; ``_parent_row`` is their statement),
  ``transaction details`` (``TxDtls``; ``_parent_row`` is their entry) and ``group header``.
* **Columns** are the element paths below the row, without namespaces, as for other XML (ADR-0022): ``Amt``,
  ``Amt/@Ccy``, ``CdtDbtInd``, ``BookgDt/Dt``, ``ValDt/Dt``, ``AcctSvcrRef``, ``NtryDtls/Btch/NbOfTxs``;
  ``Acct/Id/IBAN``, ``FrToDt/FrDtTm`` on a statement; ``RltdPties/Dbtr/Nm``, ``RmtInf/Ustrd`` on a detail. A path
  repeated in one row keeps every value, one per line.
* **Values** as received (plan D8): ``2024-04-01``, ``1250.00`` and ``DBIT``; the amount's sign is the separate
  ``CdtDbtInd``, never applied.

Rows locate as ``path=/Document/BkToCstmrStmt/Stmt[1]/Ntry[3]`` (1-based among same-named siblings). The file is
streamed (one entry in memory at a time) through defusedxml: ``UNSAFE_XML`` for entity declarations and external
references, ``CORRUPT_FILE`` when it is not well-formed.
"""

from __future__ import annotations

import io
from collections import Counter
from dataclasses import dataclass, field
from xml.etree.ElementTree import Element
from xml.etree.ElementTree import ParseError as XMLParseError

from defusedxml import DefusedXmlException
from defusedxml.ElementTree import iterparse

from parse_worker.contracts import CORRUPT_FILE, STRUCTURE_TOO_COMPLEX, UNSAFE_XML
from parse_worker.formats.base import ParseError
from parse_worker.formats.structured import MAX_DEPTH, Sink, _Row, _Table

SCHEMA_INSTANCE = "{http://www.w3.org/2001/XMLSchema-instance}"
MAX_RECORD_VALUES = 1_000_000  # values in one row (one row is held in memory until its end tag)
STATEMENTS = "statements"
RECORDS = {  # (parent element, element) → table
    ("BkToCstmrStmt", "Stmt"): STATEMENTS,
    ("Stmt", "Bal"): "balances",
    ("Stmt", "Ntry"): "transactions",
    ("NtryDtls", "TxDtls"): "transaction details",
    ("BkToCstmrStmt", "GrpHdr"): "group header",
}
TABLES = [  # (name, locator path, parent table): the order they are handed out in
    (STATEMENTS, "Stmt", None),
    ("balances", "Stmt/Bal", STATEMENTS),
    ("transactions", "Stmt/Ntry", STATEMENTS),
    ("transaction details", "Stmt/Ntry/NtryDtls/TxDtls", "transactions"),
    ("group header", "GrpHdr", None),
]


def local(name: str) -> str:
    return name.rsplit("}", 1)[-1]


@dataclass(eq=False)
class _Record:
    table: _Table
    row: _Row
    values: dict[str, str] = field(default_factory=dict)
    count: int = 0

    def add(self, column: str, value: str) -> None:
        self.count += 1
        if self.count > MAX_RECORD_VALUES:
            raise ParseError(STRUCTURE_TOO_COMPLEX, f"a record with more than {MAX_RECORD_VALUES:,} values")
        old = self.values.get(column)
        self.values[column] = value if old is None else f"{old}\n{value}"


@dataclass(eq=False)
class _Frame:
    element: Element
    name: str
    step: str  # ``Ntry[3]``
    record: _Record | None = None
    children: Counter[str] = field(default_factory=Counter)
    has_children: bool = False


class _NoBom(io.TextIOBase):
    """The text without a byte-order mark the codec kept."""

    def __init__(self, inner: io.TextIOBase) -> None:
        self.inner = inner
        self.first = True

    def readable(self) -> bool:
        return True

    def read(self, size: int | None = -1) -> str:
        data = self.inner.read(-1 if size is None else size)
        if self.first and data:
            self.first = False
            data = data.removeprefix("﻿")
        return data


class _Reader:
    def __init__(self, sink: Sink, max_depth: int) -> None:
        self.sink = sink
        self.max_depth = max_depth
        self.stack: list[_Frame] = []
        self.records = 0
        self.outside = 0
        for name, path, parent in TABLES:
            sink.table((name,), name, path, sink.tables[(parent,)] if parent else None)

    def innermost(self) -> tuple[int, _Record] | None:
        for depth in range(len(self.stack) - 1, -1, -1):
            record = self.stack[depth].record
            if record is not None:
                return depth, record
        return None

    def value(self, column_steps: list[str], value: str) -> None:
        found = self.innermost()
        if found is None:
            self.outside += 1
            return
        depth, record = found
        names = [frame.name for frame in self.stack[depth + 1 :]] + column_steps
        record.add("/".join(names), value)

    def start(self, element: Element) -> None:
        if len(self.stack) >= self.max_depth:
            raise ParseError(STRUCTURE_TOO_COMPLEX, f"elements nested deeper than {self.max_depth} levels")
        name = local(element.tag)
        parent = self.stack[-1] if self.stack else None
        index = 1
        if parent is not None:
            parent.has_children = True
            parent.children[name] += 1
            index = parent.children[name]
        frame = _Frame(element, name, f"{name}[{index}]" if parent is not None else name)  # as ADR-0022
        table_name = RECORDS.get((parent.name, name)) if parent is not None else None
        enclosing = self.innermost()
        if table_name is not None:
            table = self.sink.tables[(table_name,)]
            linked = enclosing is not None and table.parent is not None and enclosing[1].table is table.parent
            path = "/" + "/".join([*(f.step for f in self.stack), frame.step])
            row = self.sink.open_row(table, enclosing[1].row if linked and enclosing else None, 0, path)
            frame.record = _Record(table, row)
        self.stack.append(frame)
        for attribute, value in element.attrib.items():
            if value.strip() and not attribute.startswith(
                SCHEMA_INSTANCE
            ):  # ``xsi:schemaLocation``: not data
                self.value([f"@{local(attribute)}"], value)

    def end(self, element: Element) -> None:
        frame = self.stack.pop()
        if not frame.has_children and element.text and element.text.strip():
            self.value([frame.name], element.text)  # a leaf: its children were removed as they ended
        record = frame.record
        if record is not None:
            for column, value in record.values.items():
                self.sink.set(record.row, column, value)
            self.sink.close_row(record.row)
            self.records += 1
        if self.stack:
            self.stack[-1].element.remove(element)  # read: let it go (one entry in memory at a time)

    def warnings(self) -> list[str]:
        if not self.outside:
            return []
        return [f"{self.outside:,} values outside the statements and the group header are not read"]


def read_camt(text: io.TextIOBase, sink: Sink, *, max_depth: int = MAX_DEPTH) -> int:
    """Every statement, balance, entry and detail of the file into the sink; returns how many rows there were."""
    reader = _Reader(sink, max_depth)
    try:
        for event, element in iterparse(_NoBom(text), events=("start", "end")):
            if event == "start":
                reader.start(element)
            else:
                reader.end(element)
    except DefusedXmlException:
        raise ParseError(UNSAFE_XML, "the file declares entities or external references") from None
    except XMLParseError as exc:
        line, column = getattr(exc, "position", (0, 0))
        raise ParseError(CORRUPT_FILE, f"not well-formed XML at line {line}, column {column}") from None
    sink.warnings.extend(reader.warnings())
    return reader.records


__all__ = ["local", "read_camt"]

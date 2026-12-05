"""QuickBooks Desktop IIF files (P1-T6b, SPEC §5.7 "Accounting exports"): one table per record type (ADR-0026).

An IIF file is tab-separated text in blocks. A header line names a record type and its fields
(``!ACCNT<TAB>NAME<TAB>ACCNTTYPE``); the lines after it that start with that type are its records
(``ACCNT<TAB>Sales<TAB>INC``). A header may come again with other fields: records follow the latest one.
Transactions are blocks: a ``TRNS`` line, its ``SPL`` (split) lines, then ``ENDTRNS``.

* **Tables:** ``accounts`` (ACCNT), ``customers`` (CUST), ``vendors`` (VEND), ``items`` (INVITEM), ``employees``
  (EMP), ``classes`` (CLASS), ``transactions`` (TRNS) and ``transaction splits`` (SPL; each row starts with
  ``_parent_row``, the transaction it belongs to), …; another record type is named after itself, in lowercase.
* **Columns:** the header's field names as written (``TRNSTYPE``, ``DATE``, ``ACCNT``, ``AMOUNT``). Values past
  the header's last field go to ``_extra_1``, ``_extra_2``, … and the lines are counted.
* **Values** as received (plan D8): ``7/1/2024``, ``-1250.00``; a value in double quotes loses them; an empty value
  is null.
* **Nothing is dropped:** a record whose type has no header yet goes to ``quarantined rows`` (its line as text), and
  a split outside a transaction block is kept without a parent; both are counted in the warnings.

Rows locate as ``line=17``. QuickBooks writes IIF in the Windows code page; the code page is detected as for
delimited text. ``.qbo`` (Web Connect) files are OFX inside and go to the bank-statement parser (P1-T6c).
"""

from __future__ import annotations

import codecs
import io
import tempfile
import threading
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from parse_worker.contracts import CORRUPT_FILE, NO_TABLES_FOUND, SniffResult
from parse_worker.formats.base import ExtractedTable, ParseError, ParseSource, row_locator
from parse_worker.formats.delimited import detect_encoding
from parse_worker.formats.structured import MAX_COLUMNS, MAX_TABLES, QUARANTINE, Sink, _Row

MAX_LINE = 1024 * 1024  # characters in one line
SAMPLE_BYTES = 64 * 1024  # start of the file that decides an undeclared code page
TRANSACTION, SPLIT, END = "TRNS", "SPL", "ENDTRNS"
TABLES = {
    TRANSACTION: "transactions",
    SPLIT: "transaction splits",
    "ACCNT": "accounts",
    "CUST": "customers",
    "VEND": "vendors",
    "EMP": "employees",
    "OTHERNAME": "other names",
    "INVITEM": "items",
    "CLASS": "classes",
    "HDR": "file header",
    "CTYPE": "customer types",
    "VTYPE": "vendor types",
    "TERMS": "terms",
    "PAYMETH": "payment methods",
    "SHIPMETH": "shipping methods",
    "SALESREP": "sales reps",
    "TIMEACT": "time activities",
    "BUD": "budgets",
    "INVMEMO": "invoice memos",
    "TODO": "to-dos",
    "PRICELEVEL": "price levels",
    "CUSTNAMEDICT": "custom name fields",
    "CUSTITEMDICT": "custom item fields",
}

_ERRORS = "dcs-iif-replace"
_undecodable = threading.local()


def _replace_and_count(exc: UnicodeError) -> tuple[str, int]:
    if not isinstance(exc, UnicodeDecodeError):
        raise exc
    _undecodable.count = getattr(_undecodable, "count", 0) + (exc.end - exc.start)
    return "�", exc.end


codecs.register_error(_ERRORS, _replace_and_count)


def unquoted(value: str) -> str:
    return value[1:-1] if len(value) >= 2 and value[0] == value[-1] == '"' else value


def _lines(text: io.TextIOBase) -> Iterator[str]:
    first = True
    while True:
        line = text.readline(MAX_LINE + 2)  # room for the line break
        if not line:
            return
        line = line.rstrip("\r\n")
        if first:
            line, first = line.removeprefix("﻿"), False  # a byte order mark the codec kept
        if len(line) > MAX_LINE:
            raise ParseError(CORRUPT_FILE, f"a line of the IIF file is longer than {MAX_LINE:,} characters")
        yield line


@dataclass
class _Counts:
    homeless: int = 0  # records of a type with no header line before them
    orphans: int = 0  # splits outside a transaction block
    extras: int = 0  # records with more values than their header names

    def warnings(self) -> list[str]:
        out = []
        if self.homeless:
            out.append(
                f"{self.homeless:,} lines have a record type with no header line before them; "
                "they are kept in quarantined rows"
            )
        if self.orphans:
            out.append(f"{self.orphans:,} split lines (SPL) are outside a transaction block (TRNS … ENDTRNS)")
        if self.extras:
            out.append(
                f"{self.extras:,} lines have more values than their header names; see the _extra columns"
            )
        return out


def read_iif(text: io.TextIOBase, sink: Sink) -> int:
    """Every record of the file into the sink; returns how many there were."""
    headers: dict[str, list[str]] = {}
    transaction: _Row | None = None
    counts = _Counts()
    records = 0
    for number, line in enumerate(_lines(text), start=1):
        if not line.strip():
            continue
        fields = line.split("\t")
        kind = fields[0].strip()
        if kind.startswith("!"):
            names = [unquoted(name.strip()) for name in fields[1:]]
            while names and not names[-1]:
                names.pop()  # trailing tabs
            headers[kind[1:].upper()] = names
            continue
        kind = kind.upper()
        if kind == END:
            transaction = None
            continue
        header = headers.get(kind)
        if header is None:
            counts.homeless += 1
            table = sink.table(("quarantine",), QUARANTINE, "", None, last=True)
            row = sink.open_row(table, None, number, "")
            sink.set(row, "line", line)
            sink.close_row(row)
            continue
        parent: _Row | None = None
        if kind == SPLIT:
            owner = sink.table((TRANSACTION,), TABLES[TRANSACTION], TRANSACTION, None)
            table = sink.table((SPLIT,), TABLES[SPLIT], SPLIT, owner)
            parent = transaction
            counts.orphans += parent is None
        else:
            table = sink.table((kind,), TABLES.get(kind, kind.lower()), kind, None)
        row = sink.open_row(table, parent, number, "")
        values = fields[1:]
        counts.extras += len(values) > len(header) and any(v.strip() for v in values[len(header) :])
        for i, raw in enumerate(values):
            value = unquoted(raw)
            if not value:
                continue
            named = i < len(header)
            column = (header[i] or f"_column_{i + 1}") if named else f"_extra_{i - len(header) + 1}"
            sink.set(row, column, value)
        sink.close_row(row)
        records += 1
        if kind == TRANSACTION:
            transaction = row
    sink.warnings.extend(counts.warnings())
    return records


def iif_encoding(path: Path, hint: str | None) -> str:
    if hint:
        return hint
    with path.open("rb") as fh:
        head = fh.read(SAMPLE_BYTES)
    return detect_encoding(head, complete=len(head) < SAMPLE_BYTES)


def locate(line: int, _path: str) -> str:
    return row_locator(line=line)


@dataclass
class IifParser:
    name: str = "quickbooks"
    version: str = "1"
    formats: frozenset[str] = frozenset({"iif"})
    max_tables: int = MAX_TABLES
    max_columns: int = MAX_COLUMNS

    def detect(self, sniff: SniffResult) -> float:
        return 0.9 if sniff.format in self.formats else 0.0

    def parse(self, source: ParseSource) -> Iterator[ExtractedTable]:
        encoding = iif_encoding(source.path, source.sniff.encoding)
        with tempfile.TemporaryDirectory(dir=source.path.parent, prefix="iif-") as work:
            sink = Sink(Path(work), max_tables=self.max_tables, max_columns=self.max_columns)
            _undecodable.count = 0
            with source.path.open("rb") as raw:
                text = io.TextIOWrapper(raw, encoding=encoding, errors=_ERRORS, newline="")
                records = read_iif(text, sink)
            if not records:
                raise ParseError(NO_TABLES_FOUND, "the IIF file holds header lines but no records")
            replaced = getattr(_undecodable, "count", 0)
            if replaced:
                sink.warnings.append(
                    f"{replaced:,} bytes could not be read as text in the file's code page and were replaced"
                )
            yield from sink.extracted(locate)


__all__ = ["IifParser", "read_iif", "unquoted"]

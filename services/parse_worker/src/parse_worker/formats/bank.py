"""Bank statements (P1-T6c, SPEC §5.7 "Bank & finance", ADR-0027): OFX (``.ofx``, ``.qfx``, ``.qbo``), QIF, SWIFT
MT940 and ISO 20022 CAMT.053 → a ``statements`` table and a ``transactions`` table, with more where the format has
more (balances, splits, entry details, investment records).

Each format keeps its own vocabulary (OFX tags, CAMT element paths, the names the QIF and SWIFT specifications give
their field codes) and every value as received (plan D8): no amount is re-signed, no date re-written, nothing
converted. ADR-0027 lists where each format keeps the date, the amount and its sign, the description and the
references, for the mapping templates of Floor 2. The readers are ``formats.ofx``, ``qif``, ``mt940`` and ``camt``.
"""

from __future__ import annotations

import tempfile
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from parse_worker.contracts import NO_TABLES_FOUND, SniffResult
from parse_worker.formats.base import ExtractedTable, ParseError, ParseSource, row_locator
from parse_worker.formats.camt import read_camt
from parse_worker.formats.mt940 import read_mt940
from parse_worker.formats.ofx import ofx_encoding, read_ofx
from parse_worker.formats.qif import read_qif
from parse_worker.formats.structured import MAX_COLUMNS, MAX_DEPTH, MAX_TABLES, Sink, xml_locator
from parse_worker.formats.tally import xml_encoding
from parse_worker.formats.textio import file_encoding, open_text, reset_undecodable, undecodable_warning

EMPTY = {
    "ofx": "the OFX file holds no statements",
    "qif": "the QIF file holds no records",
    "mt940": "the MT940 file holds no statements",
    "camt053": "the CAMT.053 file holds no statements",
}


def line_locator(line: int, _path: str) -> str:
    return row_locator(line=line)


@dataclass
class BankParser:
    name: str = "bank"
    version: str = "1"
    formats: frozenset[str] = frozenset({"ofx", "qif", "mt940", "camt053"})
    max_depth: int = MAX_DEPTH
    max_tables: int = MAX_TABLES
    max_columns: int = MAX_COLUMNS

    def detect(self, sniff: SniffResult) -> float:
        return 0.9 if sniff.format in self.formats else 0.0

    def parse(self, source: ParseSource) -> Iterator[ExtractedTable]:
        fmt, path, hint = source.sniff.format, source.path, source.sniff.encoding
        with tempfile.TemporaryDirectory(dir=path.parent, prefix="bank-") as work:
            sink = Sink(Path(work), max_tables=self.max_tables, max_columns=self.max_columns)
            reset_undecodable()
            with path.open("rb") as raw:
                if fmt == "ofx":
                    read_ofx(open_text(raw, ofx_encoding(path, hint)), sink, max_depth=self.max_depth)
                elif fmt == "camt053":
                    read_camt(open_text(raw, xml_encoding(path, hint)), sink, max_depth=self.max_depth)
                elif fmt == "qif":
                    read_qif(open_text(raw, file_encoding(path, hint)), sink)
                else:
                    read_mt940(open_text(raw, file_encoding(path, hint)), sink)
            if not any(table.columns for table in sink.tables.values() if not table.last):
                raise ParseError(NO_TABLES_FOUND, EMPTY.get(fmt, "the file holds no statements"))
            warning = undecodable_warning("the file's encoding")
            if warning:
                sink.warnings.append(warning)
            yield from sink.extracted(xml_locator if fmt == "camt053" else line_locator)


__all__ = ["BankParser"]

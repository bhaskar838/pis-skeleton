"""The format registry (P1-T3a): which parser handles a sniffed file.

Several parsers may claim a format: an XML file can be a Tally export, a CAMT.053 statement or plain records. Each
candidate scores the sniff result with ``detect()``; the best score above zero wins, and a tie goes to the parser
registered first (register specific parsers before generic ones). The worker's ``ingest.route`` activity asks the
registry; no candidate means the file is quarantined as ``UNSUPPORTED_FORMAT`` (SPEC §5.7: never silently dropped).
"""

from __future__ import annotations

from collections.abc import Iterable

from parse_worker.contracts import SniffResult
from parse_worker.formats.base import FormatParser
from parse_worker.sniff import MIME


class Registry:
    def __init__(self, parsers: Iterable[FormatParser] = ()) -> None:
        self._parsers: dict[str, FormatParser] = {}
        for parser in parsers:
            self.register(parser)

    def register(self, parser: FormatParser) -> None:
        if not isinstance(parser, FormatParser):
            raise TypeError(f"{parser!r} does not implement FormatParser")
        if parser.name in self._parsers:
            raise ValueError(f"parser {parser.name!r} is already registered")
        unknown = sorted(set(parser.formats) - MIME.keys())
        if unknown or not parser.formats:
            raise ValueError(f"parser {parser.name!r} claims unknown formats {unknown or '(none)'}")
        self._parsers[parser.name] = parser

    @property
    def names(self) -> list[str]:
        return list(self._parsers)

    def get(self, name: str) -> FormatParser:
        try:
            return self._parsers[name]
        except KeyError:
            raise KeyError(f"no parser named {name!r}") from None

    def choose(self, sniff: SniffResult) -> FormatParser | None:
        best: FormatParser | None = None
        best_score = 0.0
        for parser in self._parsers.values():
            if sniff.format not in parser.formats:
                continue
            score = parser.detect(sniff)
            if not 0.0 <= score <= 1.0:
                raise ValueError(f"parser {parser.name!r} scored {score}, outside 0..1")
            if score > best_score:
                best, best_score = parser, score
        return best


def default_registry() -> Registry:
    """Every parser of this build, specific ones first. Each format task (P1-T4a onwards) adds its parser here."""
    from parse_worker.formats.access import AccessParser
    from parse_worker.formats.bank import BankParser
    from parse_worker.formats.columnar import ColumnarParser
    from parse_worker.formats.contacts import ContactsParser
    from parse_worker.formats.copybook import CopybookParser
    from parse_worker.formats.dbf import DbfParser
    from parse_worker.formats.delimited import DelimitedParser
    from parse_worker.formats.documents import DocumentsRoute, ImagesRoute
    from parse_worker.formats.email import EmailParser
    from parse_worker.formats.printed import PrintedParser
    from parse_worker.formats.quickbooks import IifParser
    from parse_worker.formats.restore import MssqlRoute, RestoreRoute
    from parse_worker.formats.spreadsheet import SpreadsheetParser
    from parse_worker.formats.sqlite import SqliteParser
    from parse_worker.formats.statistical import StatisticalParser
    from parse_worker.formats.structured import StructuredParser
    from parse_worker.formats.tally import TallyParser

    return Registry(
        [
            DelimitedParser(),
            PrintedParser(),
            SpreadsheetParser(),
            StructuredParser(),
            ColumnarParser(),
            StatisticalParser(),
            SqliteParser(),
            AccessParser(),
            DbfParser(),
            TallyParser(),
            IifParser(),
            BankParser(),
            ContactsParser(),
            EmailParser(),  # an e-mail file's messages table; its attachments are expanded first (ADR-0032)
            CopybookParser(),  # never chosen by sniffing: a copybook beside the file picks it (ADR-0033)
            DocumentsRoute(),  # parsed in the parse-docs sandbox (ADR-0028)
            ImagesRoute(),  # OCR, in the parse-docs sandbox too (ADR-0030)
            RestoreRoute(),  # SQL dumps, restored in the restore sandbox (ADR-0034)
            MssqlRoute(),  # SQL Server backups, restored in the SQL Server restore sandbox (ADR-0035)
        ]
    )

"""SQL dumps: the routing half (P1-T5a, SPEC §5.7, ADR-0034).

A ``.sql`` script or a ``pg_dump -Fc`` archive is not parsed here: it is restored into a throw-away database in the
restore sandbox, whose image holds PostgreSQL and MariaDB. This entry only routes those files to the ``restore``
queue; the restore sandbox registers ``restore_runner.parser.RestoreParser`` under the same name.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass

from parse_worker.contracts import RESTORE_TASK_QUEUE, UNSUPPORTED_FORMAT, SniffResult
from parse_worker.formats.base import ExtractedTable, ParseError, ParseSource

RESTORE = "restore"
SQL_FORMATS = frozenset({"sql", "pgdump"})


@dataclass
class RestoreRoute:
    name: str = RESTORE
    version: str = "1"
    formats: frozenset[str] = SQL_FORMATS
    queue: str = RESTORE_TASK_QUEUE

    def detect(self, sniff: SniffResult) -> float:
        return 0.9 if sniff.format in self.formats else 0.0

    def parse(self, source: ParseSource) -> Iterator[ExtractedTable]:
        raise ParseError(UNSUPPORTED_FORMAT, "database dumps are restored in the restore sandbox")


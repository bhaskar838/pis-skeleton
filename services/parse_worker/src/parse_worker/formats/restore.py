"""SQL dumps and SQL Server backups: the routing half (P1-T5a, P1-T5b, SPEC §5.7, ADR-0034, ADR-0035).

A ``.sql`` script or a ``pg_dump -Fc`` archive is not parsed here: it is restored into a throw-away database in the
restore sandbox, whose image holds PostgreSQL and MariaDB. A SQL Server ``.bak`` or ``.bacpac`` goes to the SQL
Server restore sandbox, whose image holds SQL Server 2025 Express. These entries only route the files to the
``restore`` and ``restore-mssql`` queues; each sandbox registers its parser (``restore_runner.parser``,
``restore_runner.mssql``) under the same name.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass

from parse_worker.contracts import (
    RESTORE_MSSQL_TASK_QUEUE,
    RESTORE_TASK_QUEUE,
    UNSUPPORTED_FORMAT,
    SniffResult,
)
from parse_worker.formats.base import ExtractedTable, ParseError, ParseSource

RESTORE = "restore"
SQL_FORMATS = frozenset({"sql", "pgdump"})
MSSQL = "mssql"
MSSQL_FORMATS = frozenset({"mssql-bak", "bacpac"})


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


@dataclass
class MssqlRoute:
    name: str = MSSQL
    version: str = "1"
    formats: frozenset[str] = MSSQL_FORMATS
    queue: str = RESTORE_MSSQL_TASK_QUEUE

    def detect(self, sniff: SniffResult) -> float:
        return 0.9 if sniff.format in self.formats else 0.0

    def parse(self, source: ParseSource) -> Iterator[ExtractedTable]:
        raise ParseError(
            UNSUPPORTED_FORMAT, "SQL Server backups are restored in the SQL Server restore sandbox"
        )

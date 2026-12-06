"""The SQL Server restore sandbox's registry (``DCS_SANDBOX_REGISTRY=restore_runner.mssql_registry:registry``,
ADR-0035): SQL Server backups only. SQL dumps go to the restore sandbox, every other family to the main one."""

from __future__ import annotations

from parse_worker.formats.registry import Registry
from restore_runner.mssql import MssqlParser


def registry() -> Registry:
    return Registry([MssqlParser()])

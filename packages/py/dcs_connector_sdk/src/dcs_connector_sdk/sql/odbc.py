"""What a driver on an owner's machine reads: an Access file, or an ODBC data source (P5-T5c2, ADR-0180).

Only the Bridge Agent there reads one (``adapter`` ``odbc``, ADR-0179), so this connector connects nowhere: it has an
address, a user and a password of nothing, and no driver. It is here for its spec, which says how the tables an agent
found become streams, and for the ID and version their batches carry, as each engine's connector is for a database the
agent reads itself (ADR-0178). A source of channel ``database`` cannot be made of it (``on_the_machine``)."""

from __future__ import annotations

from typing import Any, ClassVar

from dcs_connector_sdk.sql.base import TableConnector

SPEC: dict[str, Any] = {
    "connector_spec_version": "2.0",
    "connector": "odbc",
    "version": "1.0.0",
    "auth": [],
    "config_schema": {"type": "object", "properties": {}, "additionalProperties": False},
    "streams": [],
    "rate_limit": {"strategy": "fixed", "default_rps": 1},
    "database": {
        "engine": "odbc",
        "namespace": "schema",
        # where SQL Server, Sybase and PostgreSQL keep an owner's tables; Access and Firebird have no namespaces
        "default_namespaces": ["dbo", "public"],
        "transport": "file",
        "networks": ["bridge"],
    },
}


class Odbc(TableConnector):
    id = "odbc"
    version = "1.0.0"
    SPEC_DOC: ClassVar[dict[str, Any]] = SPEC


__all__ = ["SPEC", "Odbc"]

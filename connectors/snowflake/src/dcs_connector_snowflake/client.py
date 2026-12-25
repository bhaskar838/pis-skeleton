"""One Snowflake database, asked over the SQL API v2: a statement is handed in and left to run, asked after until it has
an answer, and its answer read part by part.

Snowflake charges for the time a warehouse runs, a minute at the least, and a table is read by one statement. Each says
how long it may take, and one nobody waits for any more is ended: a sync that was stopped leaves nothing running at its
owner's cost."""

from __future__ import annotations

import contextlib
import re
import time
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

import requests
from sqlalchemy.engine.default import DefaultDialect
from sqlalchemy.sql import Select
from sqlalchemy.sql.compiler import IdentifierPreparer

from dcs_connector_sdk.rest import ConnectorError
from dcs_connector_sdk.sql.warehouse import Quoted, WarehouseCompiler, documented, render
from dcs_connector_sdk.types import ResolvedConfig
from dcs_connector_snowflake.values import placeholder, written

if TYPE_CHECKING:
    from dcs_connector_snowflake.connector import Snowflake

STATEMENTS = "/api/v2/statements"
FIRST_WAIT_S, LONGEST_WAIT_S = 0.2, 5.0
GRACE_S = 60  # beyond the statement's own time, which Snowflake keeps
FAILED = (408, 422)  # the statement's own end, not a question's
PART_MB = 16  # the least an answer's parts can be told to hold at most
SESSION = {"timezone": "UTC", "query_tag": "dcs", "client_result_chunk_size": PART_MB}
_PLAIN = re.compile(r"[a-z_][a-z0-9_$]*")

Row = Sequence[str | None]


class _Compiler(WarehouseCompiler):
    def placeholder(self, name: str, type_: Any) -> str:
        return placeholder(type_)


class SnowflakeSQL(DefaultDialect):
    name = "snowflake"
    statement_compiler = _Compiler
    preparer: type[IdentifierPreparer] = Quoted
    supports_statement_cache = False


SNOWFLAKE_SQL = SnowflakeSQL()


def named(typed: str) -> str:
    """The exact name of what its owner typed: Snowflake keeps a name written without quotes in capitals. One in quotes,
    or with capitals of its own, is taken as it stands."""
    text = typed.strip()
    if len(text) > 2 and text[0] == text[-1] == '"':
        return text[1:-1].replace('""', '"')
    return text.upper() if _PLAIN.fullmatch(text) else text


@dataclass(frozen=True)
class Answer:
    """A part of a statement's rows. ``total``: how many there are in all."""

    names: tuple[str, ...]
    rows: Sequence[Row]
    total: int
    last: bool


class Client:
    def __init__(self, connector: Snowflake, cfg: ResolvedConfig) -> None:
        self.connector, self.cfg, self.limits = connector, cfg, connector.limits
        # Without a warehouse and a role of its own, a statement runs in its user's
        self.within = {
            n: named(str(cfg.settings[n])) for n in ("database", "warehouse") if cfg.settings.get(n)
        }

    def query(self, statement: Select[Any]) -> Iterator[Answer]:
        """What ``statement`` answers, a part at a time."""
        asked = render(statement, SNOWFLAKE_SQL)
        return self.run(asked.text, [written(value) for _, _, value in asked.values])

    def run(self, text: str, values: Sequence[str] = ()) -> Iterator[Answer]:
        body = {
            "statement": text,
            "timeout": self.limits.statement_timeout_s,
            **self.within,
            "bindings": {str(n): {"type": "TEXT", "value": v} for n, v in enumerate(values, start=1)},
            "parameters": SESSION,
        }
        path, first = self._finished(body)
        with documented():
            about = first["resultSetMetaData"]
            names = tuple(str(column["name"]) for column in about["rowType"])
            total, parts = int(about["numRows"]), len(about.get("partitionInfo") or ()) or 1
        for part in range(parts):
            page = self.connector.ask(self.cfg, "GET", path, params={"partition": part}) if part else first
            with documented():
                rows: Sequence[Row] = page["data"]
                if any(len(row) != len(names) for row in rows):
                    raise ConnectorError("vendor_error")
            yield Answer(names, rows, total, part == parts - 1)

    def _finished(self, body: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
        """The statement's own address, and its answer once it has one; ended if that is not waited for."""
        late = time.monotonic() + self.limits.statement_timeout_s + GRACE_S
        response = self.connector.call(self.cfg, "POST", STATEMENTS, params={"async": "true"}, json=body)
        with documented():
            path = f"{STATEMENTS}/{quote(str(response.json()['statementHandle']), safe='')}"
        wait, done = FIRST_WAIT_S, response.status_code == 200
        try:
            while not done:
                if time.monotonic() > late:
                    raise ConnectorError("timed_out")
                time.sleep(wait)
                wait = min(wait * 2, LONGEST_WAIT_S)
                try:
                    response = self.connector.call(self.cfg, "GET", path)
                except ConnectorError as exc:
                    done = exc.status in FAILED
                    raise
                done = response.status_code == 200
        finally:
            if not done:
                with contextlib.suppress(ConnectorError, requests.RequestException):
                    self.connector.call(self.cfg, "POST", f"{path}/cancel")
        with documented():
            answer: dict[str, Any] = response.json()
        return path, answer


__all__ = ["SNOWFLAKE_SQL", "Answer", "Client", "Row", "named"]

"""A project of BigQuery's, asked over its REST API v2: what it holds, a table's rows as they lie, and a query's answer.

A query is charged by the bytes it scans, so each says the most it may (``maximumBytesBilled``: BigQuery refuses it
before it runs, unbilled), out of what DCS allows itself for one sync (``Limits.max_scan_bytes``). A table's own rows
(``tabledata.list``) and its description cost nothing."""

from __future__ import annotations

import time
import uuid
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from sqlalchemy.engine.default import DefaultDialect
from sqlalchemy.sql import Select
from sqlalchemy.sql.compiler import IdentifierPreparer

from dcs_connector_bigquery.values import parameter
from dcs_connector_sdk.rest import ConnectorError
from dcs_connector_sdk.sql.reading import PageSize
from dcs_connector_sdk.sql.warehouse import Quoted, WarehouseCompiler, render
from dcs_connector_sdk.types import ResolvedConfig

if TYPE_CHECKING:
    from dcs_connector_bigquery.connector import BigQuery

LISTED = 1_000  # datasets or tables a page
WAIT_MS = 10_000  # what BigQuery holds a request for while its query runs
LEAST_BILLED = 10 * 1024 * 1024  # a query that reads a table at all
INT64 = {"useInt64Timestamp": True}

Cells = Mapping[str, Any]  # a row as an answer holds it: {"f": [{"v": ...}, ...]}


class _Names(Quoted):
    def __init__(self, dialect: Any) -> None:
        super().__init__(dialect, initial_quote="`", escape_quote="`")


class _Compiler(WarehouseCompiler):
    def placeholder(self, name: str, type_: Any) -> str:
        return f"@{name}"


class GoogleSQL(DefaultDialect):
    name = "bigquery"
    statement_compiler = _Compiler
    preparer: type[IdentifierPreparer] = _Names
    supports_statement_cache = False


GOOGLE_SQL = GoogleSQL()


@contextmanager
def documented() -> Iterator[None]:
    """An answer that is not what BigQuery documents is the vendor's fault, not ours."""
    try:
        yield
    except (KeyError, IndexError, TypeError, ValueError, AttributeError, OverflowError):
        raise ConnectorError("vendor_error") from None


@dataclass(frozen=True)
class Listed:
    dataset: str
    name: str
    type: str  # TABLE, VIEW, MATERIALIZED_VIEW, EXTERNAL, SNAPSHOT


@dataclass(frozen=True)
class Answer:
    """A page of rows. ``total``: how many there are in all."""

    rows: Sequence[Cells]
    total: int
    last: bool


class Client:
    def __init__(self, connector: BigQuery, cfg: ResolvedConfig) -> None:
        self.connector, self.cfg, self.limits = connector, cfg, connector.limits
        self.project = str(cfg.settings["project"])

    def _get(self, path: str, **params: Any) -> dict[str, Any]:
        given = {k: v for k, v in params.items() if v is not None}
        return self.connector.ask(self.cfg, "GET", f"/projects/{quote(self.project)}{path}", params=given)

    def _all(self, path: str, items: str) -> Iterator[Mapping[str, Any]]:
        token: str | None = None
        while True:
            page = self._get(path, maxResults=LISTED, pageToken=token)
            yield from page.get(items) or ()
            token = page.get("nextPageToken")
            if not token:
                return

    # -- what there is ---------------------------------------------------------------------------------------------

    def allowed(self) -> None:
        """Whether the sign-in reaches the project, may see a dataset of it and may ask queries. Nothing is billed."""
        if not self._get("/datasets", maxResults=1).get("datasets"):
            raise ConnectorError("not_found")  # Google says nothing of what it does not let this sign-in see
        body = {"query": "SELECT 1", "useLegacySql": False, "dryRun": True}
        self.connector.ask(self.cfg, "POST", f"/projects/{quote(self.project)}/queries", json=body)

    def tables(self) -> list[Listed]:
        found: list[Listed] = []
        with documented():
            for dataset in self._all("/datasets", "datasets"):
                name = str(dataset["datasetReference"]["datasetId"])
                for table in self._all(f"/datasets/{quote(name)}/tables", "tables"):
                    found.append(Listed(name, str(table["tableReference"]["tableId"]), str(table["type"])))
        return sorted(found, key=lambda t: (t.dataset, t.name))

    def table(self, dataset: str, name: str) -> dict[str, Any]:
        """A table's description: its columns, its declared key, how it is partitioned and when it last changed."""
        return self._get(_path(dataset, name))

    # -- its rows ----------------------------------------------------------------------------------------------------

    def rows(self, dataset: str, name: str, start: int, most: int) -> Answer:
        """At most ``most`` rows of a table from its ``start``-th on, as they lie: BigQuery sends fewer where they are
        large."""
        path = _path(dataset, name) + "/data"
        args = {"startIndex": start, "maxResults": most, "formatOptions.useInt64Timestamp": "true"}
        page = self._get(path, **args)
        with documented():
            found, total = page.get("rows") or [], int(page["totalRows"])
        return Answer(found, total, not found or start + len(found) >= total)

    def query(self, statement: Select[Any], location: str | None, size: PageSize) -> Iterator[Answer]:
        """What ``statement`` answers, a page at a time. ``ConnectorError("cost_limit")`` when it would scan more than
        is left for this sync; it has then cost nothing.

        One that takes too long is stopped and may still be charged for, nobody says how much: this sync then asks no
        other."""
        left = self.limits.max_scan_bytes - self.connector.scanned
        if left < LEAST_BILLED:
            raise ConnectorError("cost_limit")
        asked = render(statement, GOOGLE_SQL)
        path = f"/projects/{quote(self.project)}/queries"
        body = {
            "query": asked.text,
            "useLegacySql": False,
            "parameterMode": "NAMED",
            "queryParameters": [parameter(*value) for value in asked.values],
            "maximumBytesBilled": str(left),
            "jobTimeoutMs": str(self.limits.statement_timeout_s * 1000),
            "timeoutMs": WAIT_MS,
            "maxResults": size.rows,
            "formatOptions": INT64,
            "requestId": str(uuid.uuid4()),  # sent again after a broken connection, it is the same query
            "labels": {"app": "dcs"},  # the owner finds DCS's queries by it in what Google bills them
            **({"location": location} if location else {}),
        }
        late = time.monotonic() + self.limits.statement_timeout_s + WAIT_MS / 1000
        try:
            page = self.connector.ask(self.cfg, "POST", path, json=body)
            with documented():
                job = page["jobReference"]
                more = f"/queries/{quote(str(job['jobId']))}"
                there = {"location": job.get("location"), "formatOptions.useInt64Timestamp": "true"}
            while not page.get("jobComplete"):
                if time.monotonic() > late:
                    raise ConnectorError("timed_out")
                page = self._get(more, maxResults=size.rows, timeoutMs=WAIT_MS, **there)
        except ConnectorError as exc:
            if exc.reason == "timed_out":
                self.connector.scanned = self.limits.max_scan_bytes
            raise
        with documented():
            self.connector.scanned += _billed(page)
            total = int(page.get("totalRows") or 0)
        while True:
            token = page.get("pageToken")
            yield Answer(page.get("rows") or [], total, not token)
            if not token:
                return
            page = self._get(more, maxResults=size.rows, pageToken=token, timeoutMs=WAIT_MS, **there)


def _path(dataset: str, name: str) -> str:
    return f"/datasets/{quote(dataset)}/tables/{quote(name, safe='')}"


def _billed(page: Mapping[str, Any]) -> int:
    """The bytes a finished query is charged for: what it read, by the least BigQuery bills; none from its cache."""
    if page.get("cacheHit"):
        return 0
    return max(int(page.get("totalBytesProcessed") or 0), LEAST_BILLED)


__all__ = ["GOOGLE_SQL", "Answer", "Cells", "Client", "Listed", "documented"]

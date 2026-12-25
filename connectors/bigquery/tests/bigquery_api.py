"""A stand-in for BigQuery's REST API v2 and Google's token address, as a ``requests`` adapter: the calls DCS makes and
the answers their documentation gives them, over tables held in SQLite, which reads the SQL DCS sends (names in
backticks, ``@p0``) as it is. It answers nothing else, notes every call, and is strict where Google is: a query says
what it may cost, a table that wants its partitions' column named in a query refuses one without it."""

from __future__ import annotations

import base64
import itertools
import json
import re
import sqlite3
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

import requests
from joserfc import jwt
from joserfc.jwk import RSAKey
from requests.adapters import BaseAdapter

from dcs_connector_sdk.rest import default_session

PROJECT = "acme-analytics"
TOKEN = "ya29.owner-token"
MICRO = 1_000_000
Fields = list[dict[str, Any]]


def of(name: str, kind: str, mode: str = "NULLABLE", fields: Fields | None = None) -> dict[str, Any]:
    return {"name": name, "type": kind, "mode": mode, **({"fields": fields} if fields else {})}


@dataclass
class Held:
    """A table: its description, beside its rows in SQLite."""

    dataset: str
    name: str
    fields: Fields
    type: str = "TABLE"
    size: int = 1_000
    extra: dict[str, Any] = field(default_factory=dict)
    changed: int = 1_760_000_000_000

    @property
    def path(self) -> str:
        return f"`{self.dataset}`.`{self.name}`"


class RefusedError(Exception):
    def __init__(self, status: int, reason: str, headers: dict[str, str] | None = None) -> None:
        super().__init__(reason)
        self.status, self.reason, self.headers = status, reason, headers or {}


def _v(spec: dict[str, Any], value: Any) -> Any:
    """A Python value as a cell holds it."""
    if value is None:
        return None
    if spec["mode"] == "REPEATED":
        one = {**spec, "mode": "NULLABLE"}
        return [{"v": _v(one, item)} for item in value]
    if spec["type"] == "RECORD":
        return {"f": [{"v": _v(f, value.get(f["name"]))} for f in spec["fields"]]}
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, bytes):
        return base64.b64encode(value).decode()
    if isinstance(value, datetime):
        if spec["type"] == "TIMESTAMP":
            return str(int(value.timestamp()) * MICRO + value.microsecond)
        return value.isoformat()
    return value.isoformat() if isinstance(value, date) else str(value)


def _numeric(spec: dict[str, Any]) -> bool:
    numbers = ("INTEGER", "TIMESTAMP", "FLOAT", "NUMERIC", "BIGNUMERIC")
    return spec["mode"] != "REPEATED" and spec["type"] in numbers


class Google(BaseAdapter):
    def __init__(self, public_key: str | None = None) -> None:
        super().__init__()
        self.public_key = public_key
        self.tokens = {TOKEN}
        self.issued = itertools.count(1)
        self.code: str | None = (
            None  # what the sign-in page answered; the refresh token is made with the first token
        )
        self.refresh: str | None = None
        self.held: dict[tuple[str, str], Held] = {}
        self.db = sqlite3.connect(":memory:", check_same_thread=False)
        self.calls: list[tuple[str, str]] = []  # method and path
        self.queries: list[dict[str, Any]] = []  # each query's body
        self.jobs: dict[str, dict[str, Any]] = {}
        self.refuse: Callable[[str, str], RefusedError | None] = lambda method, path: None
        self.pending = 0  # answers of "not finished yet" each query gives first
        self.cached = False
        self.page = 10_000  # rows an answer holds at most, whatever was asked

    def close(self) -> None:
        """A session was closed: Google stands."""

    def gone(self) -> None:
        self.db.close()

    # -- what it holds ---------------------------------------------------------------------------------------------

    def put(
        self, dataset: str, name: str, fields: Fields, rows: Sequence[dict[str, Any]], **about: Any
    ) -> Held:
        table = Held(dataset, name, fields, **about)
        if dataset not in {r[1] for r in self.db.execute("PRAGMA database_list")}:
            self.db.execute(f"ATTACH ':memory:' AS `{dataset}`")
        columns = ", ".join(f"`{f['name']}` {'NUMERIC' if _numeric(f) else 'TEXT'}" for f in fields)
        self.db.execute(f"CREATE TABLE {table.path} ({columns})")
        self.held[dataset, name] = table
        self.add(table, rows)
        return table

    def add(self, table: Held, rows: Sequence[dict[str, Any]]) -> None:
        for one in rows:
            cells = [_v(f, one.get(f["name"])) for f in table.fields]
            values = [json.dumps(c) if isinstance(c, list | dict) else c for c in cells]
            marks = ", ".join("?" for _ in values)
            self.db.execute(f"INSERT INTO {table.path} VALUES ({marks})", values)
        table.changed += 1_000

    def run(self, table: Held, statement: str, *values: Any) -> None:
        """As the table's owner: ``{t}`` is its name."""
        self.db.execute(statement.format(t=table.path), values)
        table.changed += 1_000

    def _rows(self, fields: Fields, found: Sequence[Sequence[Any]]) -> list[dict[str, Any]]:
        def cell(spec: dict[str, Any], value: Any) -> Any:
            nested = spec["mode"] == "REPEATED" or spec["type"] == "RECORD"
            return (
                json.loads(value) if nested and value is not None else None if value is None else str(value)
            )

        return [{"f": [{"v": cell(f, v)} for f, v in zip(fields, r, strict=True)]} for r in found]

    # -- HTTP ------------------------------------------------------------------------------------------------------

    def send(self, request: requests.PreparedRequest, *args: Any, **kwargs: Any) -> requests.Response:
        parts = urlsplit(str(request.url))
        path = unquote(parts.path)
        self.calls.append((str(request.method), path))
        headers: dict[str, str] = {}
        try:
            status, doc = 200, self._answer(request, parts.netloc, path, parse_qs(parts.query))
        except RefusedError as no:
            status, headers = no.status, no.headers
            doc = {"error": {"code": no.status, "message": "secret words", "errors": [{"reason": no.reason}]}}
        response = requests.Response()
        response.status_code, response.url, response.request = status, str(request.url), request
        response.headers.update({"Content-Type": "application/json", **headers})
        if parts.netloc == "oauth2.googleapis.com" and status != 200:
            doc = {"error": doc["error"]["errors"][0]["reason"], "error_description": "secret words"}
        response._content = json.dumps(doc).encode()
        return response

    def _answer(self, request: Any, host: str, path: str, query: dict[str, list[str]]) -> dict[str, Any]:
        if host == "oauth2.googleapis.com":
            return self._token(
                parse_qs(request.body if isinstance(request.body, str) else request.body.decode())
            )
        assert host == "bigquery.googleapis.com"
        if (no := self.refuse(str(request.method), path)) is not None:
            raise no
        if request.headers.get("Authorization", "").removeprefix("Bearer ") not in self.tokens:
            raise RefusedError(401, "authError")
        base = f"/bigquery/v2/projects/{PROJECT}"
        if not path.startswith(base):
            raise RefusedError(404, "notFound")
        rest, args = path.removeprefix(base), {k: v[0] for k, v in query.items()}
        if request.method == "POST" and rest == "/queries":
            return self._query(json.loads(request.body))
        assert request.method == "GET"
        if rest == "/datasets":
            names = sorted({d for d, _ in self.held})
            listed = [{"datasetReference": {"datasetId": d}, "location": "EU"} for d in names]
            return self._page("datasets", listed, args)
        if found := re.fullmatch(r"/datasets/([^/]+)/tables", rest):
            tables = [t for (d, _), t in sorted(self.held.items()) if d == found[1]]
            listed = [
                {"tableReference": {"datasetId": t.dataset, "tableId": t.name}, "type": t.type}
                for t in tables
            ]
            return self._page("tables", listed, args)
        if found := re.fullmatch(r"/datasets/([^/]+)/tables/([^/]+)(/data)?", rest):
            table = self.held.get((found[1], found[2]))
            if table is None:
                raise RefusedError(404, "notFound")
            return self._data(table, args) if found[3] else self._table(table)
        if found := re.fullmatch(r"/queries/([^/]+)", rest):
            assert args["location"] == "EU"
            return self._results(found[1], int(args["maxResults"]), args.get("pageToken"))
        raise RefusedError(404, "notFound")

    def _token(self, form: dict[str, list[str]]) -> dict[str, Any]:
        [grant], own = form["grant_type"], {}
        if grant == "authorization_code":
            if form["code"] != [self.code]:
                raise RefusedError(400, "invalid_grant")
            self.code, self.refresh = None, "1//owner-refresh"  # a code is good once
            own = {"refresh_token": self.refresh}
        elif grant == "refresh_token":
            if form["refresh_token"] != [self.refresh]:
                raise RefusedError(400, "invalid_grant")
        else:
            self._asserted(grant, form["assertion"][0])
        token = f"ya29.issued-{next(self.issued)}"
        self.tokens.add(token)
        return {"access_token": token, "expires_in": 3599, "token_type": "Bearer", **own}

    def _asserted(self, grant: str, assertion: str) -> None:
        assert grant == "urn:ietf:params:oauth:grant-type:jwt-bearer"
        assert self.public_key is not None
        try:
            claims = jwt.decode(assertion, RSAKey.import_key(self.public_key)).claims
        except Exception:
            raise RefusedError(400, "invalid_grant") from None
        assert claims["aud"] == "https://oauth2.googleapis.com/token"
        assert claims["scope"] == "https://www.googleapis.com/auth/bigquery.readonly"
        assert claims["exp"] - claims["iat"] <= 3600
        assert claims["iat"] <= time.time()

    def _page(self, items: str, listed: list[Any], args: dict[str, str]) -> dict[str, Any]:
        at, most = int(args.get("pageToken") or 0), min(int(args["maxResults"]), self.page)
        doc: dict[str, Any] = {items: listed[at : at + most]} if listed else {}
        return {**doc, "nextPageToken": str(at + most)} if at + most < len(listed) else doc

    def _table(self, table: Held) -> dict[str, Any]:
        count = self.db.execute(f"SELECT count(*) FROM {table.path}").fetchone()[0]
        return {
            "type": table.type,
            "location": "EU",
            "schema": {"fields": table.fields},
            "numRows": str(count),
            "numBytes": str(table.size),
            "lastModifiedTime": str(table.changed),
            **table.extra,
        }

    def _data(self, table: Held, args: dict[str, str]) -> dict[str, Any]:
        assert table.type == "TABLE", "only a table's rows are listed"
        assert args["formatOptions.useInt64Timestamp"] == "true"
        at, most = int(args["startIndex"]), min(int(args["maxResults"]), self.page)
        found = self.db.execute(f"SELECT * FROM {table.path} ORDER BY rowid").fetchall()
        rows = self._rows(table.fields, found[at : at + most])
        return {"totalRows": str(len(found)), **({"rows": rows} if rows else {})}

    def _query(self, body: dict[str, Any]) -> dict[str, Any]:
        self.queries.append(body)
        assert body["useLegacySql"] is False
        text = body["query"]
        assert text.startswith("SELECT ")
        if body.get("dryRun"):
            return {"jobComplete": True, "totalBytesProcessed": "0"}
        assert len(body["requestId"]) <= 36
        table = next(t for t in self.held.values() if t.path in text)
        assert body["location"] == "EU"
        filtered = table.extra.get("requirePartitionFilter")
        by = table.extra.get("timePartitioning") or table.extra.get("rangePartitioning") or {}
        if filtered and f"`{by.get('field', '_PARTITIONTIME')}` >=" not in text:
            raise RefusedError(400, "invalidQuery")
        if table.size > int(body["maximumBytesBilled"]):
            raise RefusedError(400, "bytesBilledLimitExceeded")
        values = {}
        for one in body["queryParameters"]:
            kind, value = one["parameterType"]["type"], one["parameterValue"]["value"]
            if kind == "TIMESTAMP":
                moment = datetime.fromisoformat(value)
                assert moment.tzinfo == UTC
                value = (
                    int(moment.timestamp()) if moment.year > 1 else -(10**12)
                ) * MICRO + moment.microsecond
            values[one["name"]] = float(value) if kind in ("INT64", "FLOAT64", "NUMERIC") else value
        found = self.db.execute(text, values)
        names = [c[0] for c in found.description]
        plain = {f["name"]: f for f in table.fields}
        fields = [plain.get(n, of(n, "INTEGER")) for n in names]
        job = f"job_{len(self.jobs) + 1}"
        rows = self._rows(fields, found.fetchall())
        self.jobs[job] = {"rows": rows, "pending": self.pending, "bytes": table.size}
        return self._results(job, int(body["maxResults"]), None)

    def _results(self, job: str, most: int, token: str | None) -> dict[str, Any]:
        held = self.jobs[job]
        doc: dict[str, Any] = {"jobReference": {"jobId": job, "location": "EU"}, "jobComplete": True}
        if held["pending"]:
            held["pending"] -= 1
            return {**doc, "jobComplete": False}
        at = int(token or 0)
        rows = held["rows"][at : at + min(most, self.page)]
        doc |= {
            "totalRows": str(len(held["rows"])),
            "totalBytesProcessed": str(held["bytes"]),
            "cacheHit": self.cached,
        }
        if rows:
            doc["rows"] = rows
        if at + len(rows) < len(held["rows"]):
            doc["pageToken"] = str(at + len(rows))
        return doc

    # -- used by the tests --------------------------------------------------------------------------------------------

    def session(self) -> requests.Session:
        session = default_session(max_attempts=3, backoff=0)
        session.mount("https://", self)
        return session

    def other_than_reading(self) -> list[str]:
        """What it was asked that is not reading: nothing, or a test fails."""
        said = [f"{m} {p}" for m, p in self.calls if m != "GET" and not p.endswith(("/queries", "/token"))]
        return said + [
            q["query"] for q in self.queries if not q["query"].startswith("SELECT ") or ";" in q["query"]
        ]

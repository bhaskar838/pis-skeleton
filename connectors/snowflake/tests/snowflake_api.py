"""A stand-in for Snowflake's SQL API v2, as a ``requests`` adapter: the calls DCS makes and the answers their
documentation gives them, over a database held in SQLite, which reads the SQL DCS sends as it is (names in double
quotes, ``?``) with Snowflake's few functions beside it. It answers nothing else, notes every statement, and is strict
where Snowflake is: a token is signed with the user's key and under a minute old, a name is matched to the letter."""

from __future__ import annotations

import base64
import hashlib
import itertools
import json
import re
import sqlite3
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from datetime import time as clock_time
from typing import Any
from urllib.parse import parse_qs, urlsplit

import requests
from joserfc import jwt
from joserfc.jwk import RSAKey
from requests.adapters import BaseAdapter

from dcs_connector_sdk.rest import default_session

ACCOUNT, USER, DATABASE = "ACME-ANALYTICS", "DCS_READER", "SHOPDB"
HOST = "acme-analytics.snowflakecomputing.com"
MOMENT = r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{9}"
WRITTEN = {
    'YYYY-MM-DD"T"HH24:MI:SS.FF9TZH:TZM': MOMENT + r"[+-]\d\d:\d\d",
    'YYYY-MM-DD"T"HH24:MI:SS.FF9': MOMENT,
    "YYYY-MM-DD": r"\d{4}-\d\d-\d\d",
    "HH24:MI:SS.FF9": r"\d\d:\d\d:\d\d\.\d{9}",
}
DOCUMENTS = ("VARIANT", "ARRAY", "OBJECT")


@dataclass(frozen=True)
class Col:
    name: str
    type: str
    nullable: bool = True
    precision: int | None = None
    scale: int | None = None


def number(name: str, scale: int = 0, nullable: bool = True) -> Col:
    return Col(name, "NUMBER", nullable, 38, scale)


@dataclass
class Held:
    """A table: its description, beside its rows in SQLite."""

    schema: str
    name: str
    columns: list[Col]
    type: str = "BASE TABLE"
    key: tuple[str, ...] = ()
    about: dict[str, str] = field(default_factory=dict)
    changed: int = 1

    @property
    def path(self) -> str:
        return f'"{self.schema}"."{self.name}"'


class RefusedError(Exception):
    def __init__(self, status: int, code: str = "", state: str = "") -> None:
        super().__init__(code)
        self.status, self.code, self.state = status, code, state


def stored(column: Col, value: Any) -> Any:
    """A Python value as the stand-in holds it, which is how Snowflake would write it."""
    if value is None or isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, bytes):
        return value.hex().upper()
    if isinstance(value, datetime):
        text = value.replace(tzinfo=None).isoformat(timespec="microseconds") + "000"
        return (
            text if value.tzinfo is None else text + value.strftime("%z")[:3] + ":" + value.strftime("%z")[3:]
        )
    if isinstance(value, clock_time):
        return value.isoformat(timespec="microseconds") + "000"
    if isinstance(value, date):
        return value.isoformat()
    return json.dumps(value) if column.type in DOCUMENTS else float(value) if column.scale else value


def _to_char(value: Any, form: str) -> Any:
    assert value is None or re.fullmatch(WRITTEN[form], value), (value, form)
    return value


class Warehouse(BaseAdapter):
    """One account with one database, for one user."""

    def __init__(self, public_key: str) -> None:
        super().__init__()
        self.public_key = public_key
        self.held: dict[tuple[str, str], Held] = {}
        self.links: list[dict[str, str]] = []
        self.db = sqlite3.connect(":memory:", check_same_thread=False)
        for name in (
            "TO_TIMESTAMP_TZ",
            "TO_TIMESTAMP_LTZ",
            "TO_TIMESTAMP_NTZ",
            "TO_DATE",
            "TO_TIME",
            "to_char",
        ):
            self.db.create_function(name, 2, _to_char)
        self.db.create_function("to_json", 1, lambda v: None if v is None else json.dumps(json.loads(v)))
        self.db.create_function("TO_BINARY", 2, lambda v, _: v.upper())
        self.db.execute("ATTACH ':memory:' AS \"INFORMATION_SCHEMA\"")
        self.calls: list[tuple[str, str]] = []
        self.statements: list[dict[str, Any]] = []  # each statement's body
        self.jobs: dict[str, dict[str, Any]] = {}
        self.cancelled: list[str] = []
        self.numbers = itertools.count(1)
        self.refuse: Callable[[str, str], RefusedError | None] = lambda method, text: None
        self.pending = 0  # answers of "not finished yet" each statement gives first
        self.at_once = False
        self.part = 10_000  # rows a part of an answer holds

    def close(self) -> None:
        """A session was closed: Snowflake stands."""

    def gone(self) -> None:
        self.db.close()

    # -- what it holds ---------------------------------------------------------------------------------------------

    def put(
        self, schema: str, name: str, columns: list[Col], rows: Sequence[dict[str, Any]] = (), **about: Any
    ) -> Held:
        table = Held(schema, name, columns, **about)
        if schema not in {r[1] for r in self.db.execute("PRAGMA database_list")}:
            self.db.execute(f"ATTACH ':memory:' AS \"{schema}\"")
        kinds = {"NUMBER": "NUMERIC", "FLOAT": "REAL"}
        shape = ", ".join(f'"{c.name}" {kinds.get(c.type, "TEXT")}' for c in columns)
        self.db.execute(f"CREATE TABLE {table.path} ({shape})")
        self.held[schema, name] = table
        self.add(table, rows)
        return table

    def add(self, table: Held, rows: Sequence[dict[str, Any]]) -> None:
        for row in rows:
            marks = ", ".join("?" for _ in table.columns)
            values = [stored(c, row.get(c.name)) for c in table.columns]
            self.db.execute(f"INSERT INTO {table.path} VALUES ({marks})", values)
        table.changed += 1

    def run(self, table: Held, statement: str, *values: Any) -> None:
        """As the table's owner: ``{t}`` is its name."""
        self.db.execute(statement.format(t=table.path), values)
        table.changed += 1

    def _describe(self) -> None:
        """INFORMATION_SCHEMA as it stands now."""
        self.db.execute('DROP TABLE IF EXISTS "INFORMATION_SCHEMA"."TABLES"')
        self.db.execute('DROP TABLE IF EXISTS "INFORMATION_SCHEMA"."COLUMNS"')
        self.db.execute(
            'CREATE TABLE "INFORMATION_SCHEMA"."TABLES" (TABLE_SCHEMA, TABLE_NAME, TABLE_TYPE, IS_DYNAMIC, IS_HYBRID, '
            "IS_ICEBERG, ROW_COUNT NUMERIC, LAST_ALTERED)"
        )
        self.db.execute(
            'CREATE TABLE "INFORMATION_SCHEMA"."COLUMNS" (TABLE_SCHEMA, TABLE_NAME, COLUMN_NAME, DATA_TYPE, '
            "IS_NULLABLE, ORDINAL_POSITION NUMERIC, NUMERIC_PRECISION NUMERIC, NUMERIC_SCALE NUMERIC)"
        )
        own = Held("INFORMATION_SCHEMA", "TABLES", [Col("TABLE_NAME", "TEXT")], "VIEW")
        for t in [*self.held.values(), own]:
            count = None
            if t is not own:
                count = self.db.execute(f"SELECT count(*) FROM {t.path}").fetchone()[0]
            flags = [t.about.get(k, "NO") for k in ("IS_DYNAMIC", "IS_HYBRID", "IS_ICEBERG")]
            moved = datetime.fromtimestamp(1_760_000_000 + t.changed, UTC)
            altered = stored(Col("", "TIMESTAMP_LTZ"), moved)
            rows = None if t.type.endswith("VIEW") else count
            line = [t.schema, t.name, t.type, *flags, rows, altered]
            self.db.execute(f'INSERT INTO "INFORMATION_SCHEMA"."TABLES" VALUES ({", ".join("?" * 8)})', line)
            for n, c in enumerate(t.columns, start=1):
                about = [c.name, c.type, "YES" if c.nullable else "NO", n, c.precision, c.scale]
                self.db.execute(
                    f'INSERT INTO "INFORMATION_SCHEMA"."COLUMNS" VALUES ({", ".join("?" * 8)})',
                    [t.schema, t.name, *about],
                )

    # -- HTTP ------------------------------------------------------------------------------------------------------

    def send(self, request: requests.PreparedRequest, *args: Any, **kwargs: Any) -> requests.Response:
        parts = urlsplit(str(request.url))
        assert parts.netloc == HOST
        self.calls.append((str(request.method), parts.path))
        try:
            status, doc = self._answer(request, parts.path, parse_qs(parts.query))
        except RefusedError as no:
            status = no.status
            doc = {"code": no.code, "sqlState": no.state, "message": "secret words"}
        response = requests.Response()
        response.status_code, response.url, response.request = status, str(request.url), request
        response.headers["Content-Type"] = "application/json"
        response._content = json.dumps(doc).encode()
        return response

    def _signed(self, headers: Any) -> None:
        assert headers["X-Snowflake-Authorization-Token-Type"] == "KEYPAIR_JWT"
        assert headers["User-Agent"]
        key = RSAKey.import_key(self.public_key)
        try:
            claims = jwt.decode(
                headers["Authorization"].removeprefix("Bearer "), key, algorithms=["RS256"]
            ).claims
        except Exception:
            raise RefusedError(401, "390144", "08004") from None
        digest = base64.b64encode(hashlib.sha256(key.as_der(private=False)).digest()).decode()
        if (claims["iss"], claims["sub"]) != (f"{ACCOUNT}.{USER}.SHA256:{digest}", f"{ACCOUNT}.{USER}"):
            raise RefusedError(401, "394304")
        assert claims["exp"] - claims["iat"] <= 3600
        assert 0 <= time.time() - claims["iat"] < 60

    def _answer(self, request: Any, path: str, args: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        self._signed(request.headers)
        base = "/api/v2/statements"
        if request.method == "POST" and path == base:
            assert args == {"async": ["true"]}
            return self._submit(json.loads(request.body))
        handle = path.removeprefix(base + "/")
        if request.method == "POST":
            handle = handle.removesuffix("/cancel")
            self.cancelled.append(handle)
            self.jobs[handle]["pending"] = 0
            return 200, {"code": "000604"}
        assert request.method == "GET"
        return self._results(handle, int(args.get("partition", ["0"])[0]))

    def _submit(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        self.statements.append(body)
        text, values = body["statement"], body["bindings"]
        if (no := self.refuse("POST", text)) is not None:
            raise no
        if body["database"] != DATABASE or body.get("warehouse", USER) != USER:
            raise RefusedError(422, "390201", "08004")
        assert body["parameters"]["timezone"] == "UTC"
        assert 0 < body["timeout"] <= 3600
        assert text.count("?") == len(values)
        assert all(v["type"] == "TEXT" and isinstance(v["value"], str) for v in values.values())
        handle = f"01b2-{next(self.numbers)}"
        names, kinds, rows = self._shown(text) if text.startswith("SHOW ") else self._selected(text, values)
        about = [{"name": n, "type": k} for n, k in zip(names, kinds, strict=True)]
        self.jobs[handle] = {"about": about, "rows": rows, "pending": self.pending}
        if self.at_once:
            return self._results(handle, 0)
        return 202, {"code": "333334", "statementHandle": handle}

    def _selected(self, text: str, values: dict[str, Any]) -> tuple[list[str], list[str], list[list[Any]]]:
        assert text.startswith("SELECT ")
        self._describe()
        given = [values[str(n)]["value"] for n in range(1, len(values) + 1)]
        try:
            found = self.db.execute(text.replace("CAST(? AS BOOLEAN)", "?"), given)  # SQLite has none
        except sqlite3.OperationalError as exc:
            if "no such table" not in str(exc):
                raise
            raise RefusedError(422, "002003", "42S02") from None
        names = [c[0] for c in found.description]
        table = next((t for t in self.held.values() if t.path in text), None)
        of = {c.name: c for c in table.columns} if table else {}
        rows = [[self._cell(of.get(n), v) for n, v in zip(names, row, strict=True)] for row in found]
        return names, ["text"] * len(names), rows

    @staticmethod
    def _cell(column: Col | None, value: Any) -> str | None:
        if value is None:
            return None
        return f"{value:.{column.scale}f}" if column is not None and column.scale else str(value)

    def _shown(self, text: str) -> tuple[list[str], list[str], list[list[Any]]]:
        if text == "SHOW PRIMARY KEYS IN DATABASE":
            names = ["schema_name", "table_name", "column_name", "key_sequence"]
            rows = [
                [t.schema, t.name, column, str(n)]
                for t in self.held.values()
                for n, column in reversed(list(enumerate(t.key, start=1)))
            ]
        else:
            assert text == "SHOW IMPORTED KEYS IN DATABASE"
            names = [f"{side}_{what}_name" for side in ("pk", "fk") for what in ("schema", "table", "column")]
            names += ["key_sequence", "fk_name"]
            rows = [[link[n] for n in names] for link in self.links]
        return names, ["text"] * len(names), rows

    def _results(self, handle: str, part: int) -> tuple[int, dict[str, Any]]:
        job = self.jobs[handle]
        if job["pending"]:
            job["pending"] -= 1
            return 202, {"code": "333334", "statementHandle": handle}
        if (no := self.refuse("GET", handle)) is not None:
            raise no
        rows = job["rows"]
        parts = [rows[at : at + self.part] for at in range(0, len(rows), self.part)] or [[]]
        doc: dict[str, Any] = {"data": parts[part]}
        if part == 0:
            info = [{"rowCount": len(p)} for p in parts]
            about = {"numRows": len(rows), "rowType": job["about"], "partitionInfo": info}
            doc |= {"code": "090001", "statementHandle": handle, "resultSetMetaData": about}
        return 200, doc

    # -- used by the tests --------------------------------------------------------------------------------------------

    def session(self) -> requests.Session:
        session = default_session(max_attempts=3, backoff=0)
        session.mount("https://", self)
        return session

    def other_than_reading(self) -> list[str]:
        """What it was asked that is not reading: nothing, or a test fails."""
        texts = [body["statement"] for body in self.statements]
        return [t for t in texts if not t.startswith(("SELECT ", "SHOW ")) or ";" in t]

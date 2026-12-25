"""The BigQuery connector: the datasets of one Google Cloud project, over BigQuery's REST API v2 (P5-T1f, ADR-0173).

Signed in with the owner's Google account (OAuth, read-only scope) or with a service account's key, whose private half
signs a short-lived assertion here and is sent nowhere. Every table's rows are read as they lie, which Google does not
charge for; a query is asked only for what changed since the last sync, for a key nobody holds the rows to, and for a
view, within the bytes DCS allows itself per sync."""

from __future__ import annotations

import json
import re
import threading
import time
from collections import defaultdict
from collections.abc import Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date
from typing import Any

import requests

from dcs_connector_bigquery.client import Client
from dcs_connector_bigquery.tables import DAY, DAY_ROW, TABLE, Days, Stored, declared_key, fields_of
from dcs_connector_bigquery.values import KINDS, type_of
from dcs_connector_sdk.rest import REQUEST_TIMEOUT_S, ConnectorError
from dcs_connector_sdk.sql.discovery import MAX_TABLES, Discovery, candidates
from dcs_connector_sdk.sql.naming import clashing, stream_name
from dcs_connector_sdk.sql.reading import OpenTable
from dcs_connector_sdk.sql.warehouse import LOADED_AT, Warehouse, documented, signed
from dcs_connector_sdk.types import (
    CheckReason,
    ColumnInfo,
    ForeignKeyInfo,
    ResolvedConfig,
    StreamDescriptor,
    StreamSelection,
)

SCOPE = "https://www.googleapis.com/auth/bigquery.readonly"
TOKEN_URL = "https://oauth2.googleapis.com/token"  # noqa: S105 - an address; the key's own ``token_uri`` is not asked
GRANT = "urn:ietf:params:oauth:grant-type:jwt-bearer"
ASSERTION_S = 3600  # Google takes none that lives longer
RENEW_S = 300  # a token with less than this left is not used
SHARD = re.compile(r"(.+_)(\d{4})(\d{2})(\d{2})")
AT_ONCE = 8
VIEWS = ("VIEW", "MATERIALIZED_VIEW")
SLOW_DOWN = ("rateLimitExceeded", "jobRateLimitExceeded")
REASONS: dict[str, CheckReason] = {
    "bytesBilledLimitExceeded": "cost_limit",
    "resourcesExceeded": "cost_limit",  # too much for one query, whoever pays
    "responseTooLarge": "cost_limit",
    "quotaExceeded": "rate_limited",
    "timeout": "timed_out",
    "stopped": "timed_out",
    "accessDenied": "forbidden",
    "billingNotEnabled": "forbidden",
    "accessNotConfigured": "forbidden",
    "notFound": "not_found",
    **dict.fromkeys(SLOW_DOWN, "rate_limited"),
}


@dataclass(frozen=True)
class Found:
    """A stream: a table, or the tables one prefix gives a day each."""

    dataset: str
    name: str
    type: str
    days: tuple[date, ...] = ()


def _day(name: str) -> tuple[str, date] | None:
    """``events_20261225`` as its prefix and its day."""
    if (found := SHARD.fullmatch(name)) is None:
        return None
    prefix, year, month, day = found.groups()
    try:
        return prefix, date(int(year), int(month), int(day))
    except ValueError:
        return None


def _why(response: requests.Response) -> str:
    """BigQuery's code for an error; "" for an answer that names none."""
    try:
        errors = response.json()["error"]["errors"]
        return str(errors[0]["reason"])
    except (KeyError, IndexError, TypeError, ValueError):
        return ""


class BigQuery(Warehouse):
    id = "bigquery"
    version = "1.0.0"
    BASE_URL = "https://bigquery.googleapis.com/bigquery/v2"
    HOSTS = ("oauth2.googleapis.com",)
    DOCUMENTS = True

    def __init__(self, session: requests.Session, **given: Any) -> None:
        super().__init__(session, **given)
        self.scanned = 0  # bytes this sync's queries were charged for
        self._token: tuple[str, float] | None = None
        self._signing = threading.Lock()
        self._listing: dict[str, Found] | None = None

    # -- signing in ------------------------------------------------------------------------------------------------

    def settings_errors(self, cfg: ResolvedConfig) -> list[str]:
        errors = super().settings_errors(cfg)
        if not errors and cfg.auth_type == "api_key" and _account(cfg) is None:
            errors.append("/credentials/service_account_key: the whole file Google gave for the key")
        return errors

    def headers(self, cfg: ResolvedConfig) -> Mapping[str, str]:
        token = cfg.credentials["access_token"] if cfg.auth_type == "oauth2" else self._signed_in(cfg)
        return {"Authorization": f"Bearer {token}"}

    def _signed_in(self, cfg: ResolvedConfig) -> str:
        """An access token for the service account: Google gives one for an assertion its key signed."""
        with self._signing:
            moment = int(time.time())  # not the sync's clock, which stands still
            if self._token is not None and moment < self._token[1]:
                return self._token[0]
            account = _account(cfg)
            if account is None:
                raise ConnectorError("invalid_settings")
            claims = {"iss": account["client_email"], "scope": SCOPE, "aud": TOKEN_URL}
            assertion = signed(account["private_key"], {**claims, "iat": moment, "exp": moment + ASSERTION_S})
            form = {"grant_type": GRANT, "assertion": assertion}
            response = self.session.post(TOKEN_URL, data=form, timeout=REQUEST_TIMEOUT_S)
            if response.status_code >= 400:
                refused = response.status_code < 500 and response.status_code != 429
                raise ConnectorError("unauthorized" if refused else "vendor_error")
            with documented():
                answer = response.json()
                token = str(answer["access_token"])
                self._token = (token, moment + int(answer["expires_in"]) - RENEW_S)
            return token

    def answer_status(self, response: requests.Response) -> int:
        slow = response.status_code in (400, 403) and _why(response) in SLOW_DOWN
        return 429 if slow else response.status_code

    def answered(self, response: requests.Response) -> CheckReason:
        return REASONS.get(_why(response)) or super().answered(response)

    # -- what is there -----------------------------------------------------------------------------------------------

    def probe(self, cfg: ResolvedConfig) -> None:
        Client(self, cfg).allowed()

    def _streams(self, client: Client) -> tuple[dict[str, Found], int]:
        """Every stream by its name, and how many are left out because two would have one name."""
        found: list[Found] = []
        days: dict[tuple[str, str], list[date]] = defaultdict(list)
        for table in client.tables():
            sharded = _day(table.name) if table.type == TABLE else None
            if sharded is None:
                found.append(Found(table.dataset, table.name, table.type))
            else:
                days[table.dataset, sharded[0]].append(sharded[1])
        found += [Found(dataset, prefix, TABLE, tuple(sorted(of))) for (dataset, prefix), of in days.items()]
        found.sort(key=lambda f: (f.dataset, f.name))
        names = [stream_name(f.dataset, f.name) for f in found]
        clash = clashing(names)
        kept = {name: f for name, f in zip(names, found, strict=True) if name not in clash}
        return kept, len(found) - len(kept)

    def find(self, cfg: ResolvedConfig) -> Discovery:
        client = Client(self, cfg)
        streams, clash = self._streams(client)
        shown = list(streams.items())[:MAX_TABLES]
        with ThreadPoolExecutor(AT_ONCE) as pool:
            looked = tuple(pool.map(lambda item: self._look(client, *item), shown))
        return Discovery(looked, len(streams) - len(shown) + clash)

    def _look(self, client: Client, stream: str, found: Found) -> StreamDescriptor:
        name = f"{found.name}{found.days[-1]:%Y%m%d}" if found.days else found.name
        meta: Mapping[str, Any] = {}
        try:
            meta = client.table(found.dataset, name)
        except ConnectorError as exc:  # gone since it was listed, or listed to one who may not look into it
            if exc.reason not in ("not_found", "forbidden"):
                raise
        with documented():
            columns = tuple(
                ColumnInfo(str(f["name"]), type_of(f), f.get("mode") != "REQUIRED", KINDS.get(type_of(f)))
                for f in fields_of(meta)
            )
            if found.days:
                return _days(stream, found, columns)
            key = declared_key(meta)
            names = frozenset(c.name for c in columns)
            ordered = {meta.get("timePartitioning", {}).get("field"), *_first(meta.get("clustering"))}
            cursors = candidates(columns, names & LOADED_AT, frozenset(n for n in ordered if n))
            rows = meta.get("numRows") if found.type == TABLE else None
            return StreamDescriptor(
                name=stream,
                title=f"{found.dataset}.{found.name}",
                primary_key=key,
                cursor_field=None,  # the owner's choice, among ``cursor_candidates``
                supports_incremental=bool(key and cursors),
                estimated_rows=None if rows is None else int(rows),
                namespace=found.dataset,
                table=found.name,
                kind="view" if found.type in VIEWS else "table",
                columns=columns,
                foreign_keys=_foreign(meta),
                cursor_candidates=cursors,
            )

    # -- reading -----------------------------------------------------------------------------------------------------

    @contextmanager
    def opened(self, cfg: ResolvedConfig, selection: StreamSelection) -> Iterator[OpenTable]:
        client = Client(self, cfg)
        if self._listing is None:  # once a sync, however many tables it reads
            self._listing = self._streams(client)[0]
        found = self._listing.get(selection.name)
        if found is None:
            raise ConnectorError("not_found")
        if found.days:
            yield Days(client, found.dataset, found.name, found.days)
            return
        meta = client.table(found.dataset, found.name)
        with documented():
            table = Stored(client, found.dataset, found.name, meta, selection)
        yield table


def _account(cfg: ResolvedConfig) -> dict[str, str] | None:
    """The service account's e-mail and private key, from the file Google gave its owner."""
    try:
        doc = json.loads(cfg.credentials.get("service_account_key", ""))
    except ValueError:
        return None
    if not isinstance(doc, dict) or doc.get("type") != "service_account":
        return None
    held = {name: doc.get(name) for name in ("client_email", "private_key")}
    return held if all(isinstance(v, str) and v for v in held.values()) else None  # type: ignore[return-value]


def _first(clustering: Mapping[str, Any] | None) -> list[str]:
    return [str(name) for name in (clustering or {}).get("fields", ())[:1]]


def _foreign(meta: Mapping[str, Any]) -> tuple[ForeignKeyInfo, ...]:
    found = []
    for key in meta.get("tableConstraints", {}).get("foreignKeys", ()):
        pairs, there = key["columnReferences"], key["referencedTable"]
        found.append(
            ForeignKeyInfo(
                tuple(str(p["referencingColumn"]) for p in pairs),
                str(there["datasetId"]),
                str(there["tableId"]),
                tuple(str(p["referencedColumn"]) for p in pairs),
            )
        )
    return tuple(found)


def _days(stream: str, found: Found, columns: tuple[ColumnInfo, ...]) -> StreamDescriptor:
    own = (ColumnInfo(DAY, "DATE", False, "datetime"), ColumnInfo(DAY_ROW, "INT64", False, None))
    return StreamDescriptor(
        name=stream,
        title=f"{found.dataset}.{found.name}*",
        primary_key=(DAY, DAY_ROW),
        cursor_field=None,
        supports_incremental=True,
        namespace=found.dataset,
        table=f"{found.name}*",
        kind="table",
        columns=(*own, *columns),
        cursor_candidates=(DAY,),
    )


__all__ = ["BigQuery"]

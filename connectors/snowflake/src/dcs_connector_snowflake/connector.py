"""The Snowflake connector: the tables of one database, over Snowflake's SQL API v2 (P5-T1f, ADR-0174).

Signed in with a key pair DCS makes for the source: its public half goes to Snowflake with the statements that make the
user, and its private half, which nobody ever types or sees, signs a token that is good for a minute. A warehouse of its
own, the smallest, reads the tables and stops by itself a minute later."""

from __future__ import annotations

import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from typing import Any

import requests

from dcs_connector_sdk.rest import ConnectorError
from dcs_connector_sdk.sql.discovery import MAX_TABLES, Discovery, candidates
from dcs_connector_sdk.sql.naming import clashing, stream_name
from dcs_connector_sdk.sql.reading import OpenTable
from dcs_connector_sdk.sql.warehouse import LOADED_AT, Warehouse, fingerprint, signed
from dcs_connector_sdk.types import (
    CheckReason,
    ColumnInfo,
    ForeignKeyInfo,
    ResolvedConfig,
    StreamDescriptor,
    StreamSelection,
)
from dcs_connector_snowflake.client import Client
from dcs_connector_snowflake.tables import (
    VIEWS,
    Found,
    Place,
    Stored,
    fields_of,
    foreign_keys,
    listed,
    primary_keys,
    visible,
)
from dcs_connector_snowflake.values import Field
from dcs_contracts.connector_spec import ConnectorSpec

DOMAIN = ".snowflakecomputing.com"
TOKEN_S = 3600  # Snowflake takes none that lives longer
FRESH_S = 30  # nor one that reaches it a minute after it was signed
CODES: dict[str, CheckReason] = {
    "000606": "forbidden",  # no warehouse this user may use
    "000630": "timed_out",
    "090073": "cost_limit",  # the owner's own limit on what the warehouse may spend is reached
    "390201": "not_found",  # the database or the warehouse
}
STATES: dict[str, CheckReason] = {
    "02000": "not_found",
    "42S02": "not_found",
    "42501": "forbidden",
    "57014": "timed_out",
    "57P03": "forbidden",
}


def account_of(cfg: ResolvedConfig) -> str:
    """The account as its owner's page names it (``ACME-ANALYTICS``, ``xy12345.ap-south-1.aws``), with or without the
    address around it, in small letters."""
    text = str(cfg.settings.get("account") or "").strip().lower()
    return text.removeprefix("https://").removesuffix("/").removesuffix(DOMAIN)


class Snowflake(Warehouse):
    id = "snowflake"
    version = "1.0.0"
    BASE_URL = f"https://www{DOMAIN}"  # a source's own is its account's address

    def __init__(self, session: requests.Session, **given: Any) -> None:
        super().__init__(session, **given)
        self._token: tuple[str, float] | None = None
        self._listing: dict[str, Found] | None = None
        self._keys: dict[Place, tuple[str, ...]] = {}

    @classmethod
    def base_for(cls, spec: ConnectorSpec, cfg: ResolvedConfig) -> str:
        if cfg.base_url:
            return cfg.base_url
        labels = account_of(cfg).replace("_", "-").split(".")  # a certificate's name has no underscore
        if not all(label.strip("-") == label and label.replace("-", "").isalnum() for label in labels):
            raise ConnectorError("invalid_settings")
        return f"https://{'.'.join(labels)}{DOMAIN}"

    # -- signing in ------------------------------------------------------------------------------------------------

    def headers(self, cfg: ResolvedConfig) -> Mapping[str, str]:
        return {
            "Authorization": f"Bearer {self._signed_in(cfg)}",
            "X-Snowflake-Authorization-Token-Type": "KEYPAIR_JWT",
            "Accept": "application/json",
        }

    def _signed_in(self, cfg: ResolvedConfig) -> str:
        moment = time.time()  # not the sync's clock, which stands still
        if self._token is None or moment - self._token[1] > FRESH_S:
            key = cfg.credentials["private_key"]
            account = account_of(cfg).split(".")[0]  # a locator's region is no part of its name
            user = f"{account}.{cfg.settings['user']}".upper()
            claims = {"iss": f"{user}.{fingerprint(key)}", "sub": user}
            token = signed(key, {**claims, "iat": int(moment), "exp": int(moment) + TOKEN_S})
            self._token = (token, moment)
        return self._token[0]

    def answered(self, response: requests.Response) -> CheckReason:
        try:
            doc = response.json()
            code, state = str(doc.get("code")), str(doc.get("sqlState"))
        except (ValueError, AttributeError):
            code = state = ""
        if response.status_code == 408:
            return "timed_out"
        return CODES.get(code) or STATES.get(state) or super().answered(response)

    # -- what is there -----------------------------------------------------------------------------------------------

    def probe(self, cfg: ResolvedConfig) -> None:
        if not visible(Client(self, cfg)):
            raise ConnectorError("not_found")  # nor does Snowflake say what it does not let this user see

    def _streams(self, client: Client) -> tuple[dict[str, Found], int]:
        """Every stream by its name, and how many are left out because two would have one name."""
        found, defaults = listed(client), self.spec()["database"].get("default_namespaces", [])
        names = [stream_name(f.schema, f.name, defaults) for f in found]
        clash = clashing(names)
        kept = {name: f for name, f in zip(names, found, strict=True) if name not in clash}
        return kept, len(found) - len(kept)

    def find(self, cfg: ResolvedConfig) -> Discovery:
        client = Client(self, cfg)
        streams, clash = self._streams(client)
        shown = dict(list(streams.items())[:MAX_TABLES])
        if not shown:
            return Discovery((), clash)
        places = [found.place for found in shown.values()]
        fields = fields_of(client, places[0], places[-1])
        keys, links = primary_keys(client), foreign_keys(client)
        tables = tuple(
            _described(name, f, fields.get(f.place, []), keys.get(f.place, ()), links.get(f.place, ()))
            for name, f in shown.items()
        )
        return Discovery(tables, len(streams) - len(shown) + clash)

    # -- reading -----------------------------------------------------------------------------------------------------

    @contextmanager
    def opened(self, cfg: ResolvedConfig, selection: StreamSelection) -> Iterator[OpenTable]:
        client = Client(self, cfg)
        if self._listing is None:  # once a sync, however many tables it reads
            self._listing = self._streams(client)[0]
            self._keys = primary_keys(client)
        found = self._listing.get(selection.name)
        if found is None:
            raise ConnectorError("not_found")
        fields = fields_of(client, found.place, found.place)[found.place]
        yield Stored(client, found, fields, self._keys.get(found.place, ()), selection)


def _described(
    stream: str,
    found: Found,
    fields: list[Field],
    key: tuple[str, ...],
    links: tuple[ForeignKeyInfo, ...],
) -> StreamDescriptor:
    columns = tuple(ColumnInfo(f.name, f.declared, f.nullable, f.kind) for f in fields)
    cursors = candidates(columns, frozenset(c.name for c in columns if c.name.lower() in LOADED_AT))
    return StreamDescriptor(
        name=stream,
        title=f"{found.schema}.{found.name}",
        primary_key=key,
        cursor_field=None,  # the owner's choice, among ``cursor_candidates``
        supports_incremental=bool(key and cursors),
        estimated_rows=found.rows,
        namespace=found.schema,
        table=found.name,
        kind="view" if found.type in VIEWS else "table",
        columns=columns,
        foreign_keys=links,
        cursor_candidates=cursors,
    )


__all__ = ["Snowflake", "account_of"]

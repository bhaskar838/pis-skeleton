"""An API or a database source as the acquire worker reads it (ADR-0117 §2, ADR-0154).

``source`` row, channel ``api``: ``catalog_id`` names the connector, and ``config`` (never a secret) holds::

    {"auth_type": "api_key_pair", "settings": {"start_date": "2026-01-01"}, "streams": ["payments", "orders"]}

``settings`` are the connector's ``config_schema`` values; ``streams`` the streams the owner chose (empty: the spec's
default ones). Channel ``database`` holds ``tables`` instead, each a stream as discovery named it with the owner's
choices: the ``cursor`` column changes are read by (null: read whole every sync) and the ``key`` columns of a table
that has none::

    {"auth_type": "basic", "settings": {"host": ..., "port": 5432, "database": "shop"},
     "tables": [{"stream": "orders", "cursor": "updated_at", "key": []}], "settings_at": "2026-12-24T09:00:00+00:00"}

``settings_at`` (none until then) is when the owner last changed a database's settings: they may name another database,
so what was read before that is no place to go on from. ``tls`` (none: the public CAs) is what the owner trusts the
database's server by (ADR-0166): ``{"mode": "ca", "certificate": <PEM>, "check_name": true}`` or ``{"mode": "pinned",
"certificate": <PEM>}``. ``ssh`` (none: DCS connects directly) is the owner's SSH server the database is reached through
(ADR-0175): ``{"host": ..., "port": 22, "user": "dcs", "host_key": "ssh-ed25519 AAAA..."}``, its host key once the owner
has confirmed it, and the public half of DCS's own key (``key_pair``), which control-api shows.

The secret fields are one ``credential`` row: kind ``source_auth`` for keys and basic auth,
``oauth_token`` for OAuth (P4-T5b), sealed with the tenant's key under ``dcs:v1:<tenant>:<kind>:<source>``, its
plaintext a JSON object of the auth type's fields; for a host the owner typed, with that host beside them
(``credential_hosts``, ADR-0166). DCS's private key for the SSH server is another, kind ``ssh_key``. Errors name what is
wrong, never a value.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any, Literal

from dcs_connector_sdk.types import StreamSelection
from dcs_contracts.connector_spec import ConnectorSpec
from dcs_contracts.workflows import (
    SOURCE_AUTH_KIND,
    SSH_KEY_KIND,
    WEBHOOK_SECRET_FIELD,
    WEBHOOK_SECRET_KIND,
    WEBHOOK_SECRET_LENGTH,
)
from dcs_vault import build_aad

AUTH_CREDENTIAL = SOURCE_AUTH_KIND
OAUTH_CREDENTIAL = "oauth_token"
WEBHOOK_CREDENTIAL = WEBHOOK_SECRET_KIND
SSH_CREDENTIAL = SSH_KEY_KIND


class SourceConfigError(Exception):
    """The source's stored configuration cannot drive a sync; a person has to change it."""


@dataclass(frozen=True)
class SourceTls:
    """What a database's owner trusts its server by, in place of the public CAs (ADR-0166)."""

    mode: Literal["ca", "pinned"]
    certificate: str  # PEM, as control-api checked and wrote it
    check_name: bool = True


@dataclass(frozen=True)
class SourceSsh:
    """The SSH server a database is reached through (ADR-0175)."""

    host: str
    port: int
    user: str
    host_key: str | None = None  # an OpenSSH public key; None: the owner has not confirmed one yet


@dataclass(frozen=True)
class Way:
    """How a database is reached: what its server is trusted by, and the SSH server in between, if there is one, with
    DCS's own key to it."""

    tls: SourceTls | None = None
    ssh: SourceSsh | None = None
    ssh_key: str = field(default="", repr=False)


@dataclass(frozen=True)
class SourceConfig:
    auth_type: str
    settings: dict[str, Any]
    streams: tuple[str, ...]  # () : the spec's default streams
    tables: tuple[StreamSelection, ...] = ()  # a database source's
    settings_at: datetime | None = None  # a database's: states kept before it are another database's
    tls: SourceTls | None = None  # a database's; None: the public CAs
    ssh: SourceSsh | None = None  # a database's; None: DCS connects directly

    @property
    def through(self) -> str | None:
        """The host in between, which a credential is held to as well (``credential_hosts``)."""
        return None if self.ssh is None else self.ssh.host


def _table(entry: Any) -> StreamSelection:
    if not isinstance(entry, dict) or not isinstance(entry.get("stream"), str):
        raise SourceConfigError("the source's tables are not a list of streams")
    cursor, key = entry.get("cursor"), entry.get("key", [])
    if cursor is not None and not isinstance(cursor, str):
        raise SourceConfigError("a table's cursor is not a column's name")
    if not isinstance(key, list) or not all(isinstance(k, str) for k in key):
        raise SourceConfigError("a table's key is not a list of columns")
    return StreamSelection(entry["stream"], cursor=cursor, key=tuple(key))


def _tls(entry: Any) -> SourceTls | None:
    """Never less than was asked for: anything unreadable stops the source, it is not read as the public CAs."""
    if entry is None:
        return None
    if not isinstance(entry, dict) or entry.get("mode") not in ("ca", "pinned"):
        raise SourceConfigError("the source's tls is not one DCS knows")
    certificate, check_name = entry.get("certificate"), entry.get("check_name", True)
    if not isinstance(certificate, str) or not certificate or not isinstance(check_name, bool):
        raise SourceConfigError("the source's tls has no certificate")
    return SourceTls(entry["mode"], certificate, check_name and entry["mode"] == "ca")


def _ssh(entry: Any) -> SourceSsh | None:
    """As ``_tls``: a source with an SSH server DCS cannot read is not one to connect to directly."""
    if entry is None:
        return None
    given = entry if isinstance(entry, dict) else {}
    host, port, user, host_key = (given.get(k) for k in ("host", "port", "user", "host_key"))
    named = isinstance(host, str) and host and isinstance(user, str) and user
    if not named or type(port) is not int or not (host_key is None or isinstance(host_key, str)):
        raise SourceConfigError("the source's ssh is not a server DCS can sign in to")
    return SourceSsh(str(host), port, str(user), host_key)


def source_config(config: Mapping[str, Any]) -> SourceConfig:
    auth_type, settings, streams = (
        config.get("auth_type"),
        config.get("settings", {}),
        config.get("streams", []),
    )
    if not isinstance(auth_type, str) or not auth_type:
        raise SourceConfigError("the source names no auth type")
    if not isinstance(settings, dict):
        raise SourceConfigError("the source's settings are not an object")
    if not isinstance(streams, list) or not all(isinstance(s, str) for s in streams):
        raise SourceConfigError("the source's streams are not a list of names")
    if len(set(streams)) != len(streams):
        raise SourceConfigError("the source names a stream twice")
    (tables, moment), tls = chosen_tables(config), _tls(config.get("tls"))
    return SourceConfig(auth_type, settings, tuple(streams), tables, moment, tls, _ssh(config.get("ssh")))


def chosen_tables(config: Mapping[str, Any]) -> tuple[tuple[StreamSelection, ...], datetime | None]:
    """A database's chosen tables and its ``settings_at``: all that a source on a paired machine says of its own
    (ADR-0178)."""
    entries = config.get("tables", [])
    if not isinstance(entries, list):
        raise SourceConfigError("the source's tables are not a list of streams")
    tables = tuple(_table(e) for e in entries)
    if len({t.name for t in tables}) != len(tables):
        raise SourceConfigError("the source names a stream twice")
    return tables, _moment(config.get("settings_at"))


def _moment(value: Any) -> datetime | None:
    if value is None:
        return None
    try:
        found = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        found = None
    if found is None or found.tzinfo is None:
        raise SourceConfigError("the source's settings_at is not a moment")
    return found


def table_selections(
    tables: Iterable[StreamSelection], full_refresh: Iterable[str] = ()
) -> list[StreamSelection]:
    """The tables to read, in the owner's order."""
    again = set(full_refresh)
    return [replace(t, full_refresh=t.name in again) for t in tables]


def selections(
    spec: ConnectorSpec, config: SourceConfig, full_refresh: Iterable[str] = ()
) -> tuple[list[StreamSelection], list[str]]:
    """The streams to read, in the spec's order, and the chosen names the connector does not have."""
    names = [s["name"] for s in spec["streams"]]
    chosen = set(config.streams) if config.streams else {s["name"] for s in spec["streams"] if s["default"]}
    again = set(full_refresh)
    return (
        [StreamSelection(n, full_refresh=n in again) for n in names if n in chosen],
        sorted(chosen - set(names)),
    )


def credential_kind(auth_type: str) -> str:
    return OAUTH_CREDENTIAL if auth_type == "oauth2" else AUTH_CREDENTIAL


def credential_aad(tenant_id: str, kind: str, source_id: str) -> str:
    return build_aad(tenant_id, kind, source_id)


def webhook_secret_errors(fields: dict[str, str]) -> list[str]:
    """A webhook secret's one field, as control-api makes it (ADR-0127); pointers, never the value."""
    low, high = WEBHOOK_SECRET_LENGTH
    if set(fields) != {WEBHOOK_SECRET_FIELD}:
        return [f"/{WEBHOOK_SECRET_FIELD}: the only field"]
    if not low <= len(fields[WEBHOOK_SECRET_FIELD]) <= high:
        return [f"/{WEBHOOK_SECRET_FIELD}: {low} to {high} characters"]
    return []


def credential_fields(plaintext: bytes) -> dict[str, str]:
    """The opened credential's fields."""
    try:
        doc = json.loads(plaintext)
    except ValueError:
        raise SourceConfigError("the source's credential is not a JSON object") from None
    if not isinstance(doc, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in doc.items()
    ):
        raise SourceConfigError("the source's credential is not an object of text fields")
    return doc

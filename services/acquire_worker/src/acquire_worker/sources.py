"""An API source as the acquire worker reads it (ADR-0117 §2).

``source`` row, channel ``api``: ``catalog_id`` names the connector, and ``config`` (never a secret) holds::

    {"auth_type": "api_key_pair", "settings": {"start_date": "2026-01-01"}, "streams": ["payments", "orders"]}

``settings`` are the connector's ``config_schema`` values; ``streams`` the streams the owner chose (empty: the spec's
default ones). The secret fields are one ``credential`` row: kind ``source_auth`` for keys and basic auth,
``oauth_token`` for OAuth (P4-T5b), sealed with the tenant's key under ``dcs:v1:<tenant>:<kind>:<source>``, its
plaintext a JSON object of the auth type's fields. Errors name what is wrong, never a value.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from dcs_connector_sdk.types import StreamSelection
from dcs_contracts.connector_spec import ConnectorSpec
from dcs_contracts.workflows import (
    SOURCE_AUTH_KIND,
    WEBHOOK_SECRET_FIELD,
    WEBHOOK_SECRET_KIND,
    WEBHOOK_SECRET_LENGTH,
)
from dcs_vault import build_aad

AUTH_CREDENTIAL = SOURCE_AUTH_KIND
OAUTH_CREDENTIAL = "oauth_token"
WEBHOOK_CREDENTIAL = WEBHOOK_SECRET_KIND


class SourceConfigError(Exception):
    """The source's stored configuration cannot drive a sync; a person has to change it."""


@dataclass(frozen=True)
class ApiSourceConfig:
    auth_type: str
    settings: dict[str, Any]
    streams: tuple[str, ...]  # () : the spec's default streams


def api_config(config: Mapping[str, Any]) -> ApiSourceConfig:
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
    return ApiSourceConfig(auth_type, settings, tuple(streams))


def selections(
    spec: ConnectorSpec, config: ApiSourceConfig, full_refresh: Iterable[str] = ()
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

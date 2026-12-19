"""A small connector, "acme", for the SDK's tests: an offset-paged stream with a cursor and a single-page one without.

Its answers come from cassettes (``cassettes/`` and the ones tests build), replayed on dlt's retrying session.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import requests

from dcs_connector_sdk.cassette import Cassette, ReplayAdapter
from dcs_connector_sdk.rest import RestConnector, RestStream
from dcs_connector_sdk.testing import replay_session
from dcs_connector_sdk.types import ResolvedConfig

SYNC_STARTED = datetime(2026, 12, 1, tzinfo=UTC)  # 1796083200

SPEC: dict[str, Any] = {
    "connector_spec_version": "1.0",
    "connector": "acme",
    "version": "1.0.0",
    "auth": [
        {"type": "api_key", "fields": [{"name": "api_key", "title": "API key", "secret": True}]},
        {"type": "oauth2", "provider": "acme"},
    ],
    "config_schema": {
        "type": "object",
        "properties": {
            "start_date": {"type": "string", "title": "Read data from", "format": "date"},
            "region": {"type": "string", "title": "Region", "enum": ["eu", "in"], "default": "in"},
        },
        "additionalProperties": False,
    },
    "streams": [
        {
            "name": "orders",
            "title": "Orders",
            "primary_key": ["id"],
            "cursor_field": "updated_at",
            "default": True,
        },
        {"name": "plans", "title": "Plans", "primary_key": ["id"], "cursor_field": None, "default": False},
    ],
    "rate_limit": {"strategy": "header_retry_after", "default_rps": 5, "scope": "credential"},
}


class Acme(RestConnector):
    id = "acme"
    version = "1.0.0"
    BASE_URL = "https://api.acme.test"
    SPEC_DOC = SPEC
    CHECK = ("/v1/me", {})
    STREAMS: Mapping[str, RestStream] = {
        "orders": RestStream(
            path="/v1/orders",
            data_selector="data",
            paginator={"type": "offset", "limit": 2, "total_path": "total"},
            params={"updated_since": "{start}", "until": "{end}"},
            cursor_kind="datetime",
            param_format="unix",
        ),
        "plans": RestStream(path="/v1/plans", data_selector="data", paginator="single_page"),
    }

    def auth(self, cfg: ResolvedConfig) -> requests.auth.AuthBase | None:
        return None

    def headers(self, cfg: ResolvedConfig) -> dict[str, str]:
        token = cfg.credentials.get("api_key") or cfg.credentials.get("access_token", "")
        return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def acme_cls() -> type[Acme]:
    return Acme


@pytest.fixture
def cassettes() -> Path:
    return Path(__file__).parent / "cassettes"


@pytest.fixture
def cfg() -> ResolvedConfig:
    return ResolvedConfig(
        settings={"start_date": "2026-01-01"}, auth_type="api_key", credentials={"api_key": "cassette-key"}
    )


MakeAcme = Callable[..., tuple[Acme, ReplayAdapter]]


@pytest.fixture
def make_acme() -> MakeAcme:
    """An Acme on dlt's retrying session (``attempts`` tries, no waiting), answering from the given cassettes, or
    from ``adapter`` (a transport that fails)."""

    def make(
        *cassettes: Cassette, attempts: int = 2, adapter: requests.adapters.BaseAdapter | None = None
    ) -> Any:
        session, replay = replay_session(*cassettes, attempts=attempts)
        if adapter is not None:
            session.mount("https://", adapter)
        return Acme(session, clock=lambda: SYNC_STARTED), replay

    return make

"""Pipedrive (P4-T7c, ADR-0130): deals, people, organizations, activities, products, pipelines, stages and users.

What the connector relies on, from Pipedrive's API reference (the synthetic cassettes name the page of each stream):

* **Signing in**: OAuth (``oauth_providers/pipedrive.yaml``) or a personal API token. Each company has its own API
  address, ``https://<company>.pipedrive.com``: OAuth's token answer names it (``api_domain``), which DCS keeps
  (``BASE_FROM``); with an API token the owner types the company's domain (``company_domain``, checked by its
  pattern) and the token goes in the ``x-api-token`` header. A check reads the signed-in user
  (``GET /api/v1/users/me``).
* **API v2 lists** (``GET /api/v2/<entity>``) answer ``{"success", "data", "additional_data": {"next_cursor"}}``,
  500 a page at most; the next page by ``cursor``, none when ``next_cursor`` is null.
* **Increments**: deals, people, organizations and activities sorted by ``update_time``, oldest first, changed since
  the cursor (``updated_since``, RFC 3339 in UTC). The cursor is ``update_time``.
* **Read whole**: products, pipelines and stages (v2, by cursor), and the users (``GET /api/v1/users``, one answer):
  small lists the API filters by nothing.

A person's e-mail addresses and phone numbers, and a product's prices, are lists: Bronze keeps them as child tables
(``persons.emails``, ``products.prices``), which the rules and the reviewer map. A deal deleted in Pipedrive stays in
DCS as last read (ADR-0130 §6).
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any, ClassVar

import requests

from dcs_connector_sdk.rest import ConnectorError, RestConnector, RestStream
from dcs_connector_sdk.types import ResolvedConfig
from dcs_contracts.connector_spec import ConnectorSpec

LIMIT = "500"  # API v2's largest page
NEXT: dict[str, Any] = {
    "type": "cursor",
    "cursor_path": "additional_data.next_cursor",
    "cursor_param": "cursor",
}
INCREMENTAL = ("deals", "persons", "organizations", "activities")
WHOLE = ("products", "pipelines", "stages")
DOMAIN = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")


def _v2(entity: str) -> RestStream:
    if entity in INCREMENTAL:
        return RestStream(
            f"/api/v2/{entity}",
            "data",
            NEXT,
            params={
                "limit": LIMIT,
                "sort_by": "update_time",
                "sort_direction": "asc",
                "updated_since": "{start}",
            },
            cursor_kind="datetime",
            param_format="iso",
        )
    return RestStream(f"/api/v2/{entity}", "data", NEXT, params={"limit": LIMIT})


class _Token(requests.auth.AuthBase):
    """The access token as a bearer token, or an API token in ``x-api-token``."""

    def __init__(self, header: str, value: str) -> None:
        self.header, self.value = header, value

    def __call__(self, r: requests.PreparedRequest) -> requests.PreparedRequest:
        r.headers[self.header] = self.value
        return r

    def __repr__(self) -> str:
        return f"_Token({self.header}, ...)"


class Pipedrive(RestConnector):
    id = "pipedrive"
    version = "1.0.0"
    BASE_URL = "https://api.pipedrive.com"  # a source's own is its company's address
    BASE_FROM = "api_domain"
    START_SETTING = None  # a CRM's whole history matters: every stream reads from the beginning
    CHECK = ("/api/v1/users/me", {})
    STREAMS: ClassVar[Mapping[str, RestStream]] = {
        **{entity: _v2(entity) for entity in (*INCREMENTAL, *WHOLE)},
        "users": RestStream("/api/v1/users", "data", "single_page"),
    }

    @classmethod
    def base_for(cls, spec: ConnectorSpec, cfg: ResolvedConfig) -> str:
        """With an API token, the company's address from the domain the owner typed; else the SDK's rule (the
        simulator's address, or the sign-in's ``api_domain``)."""
        if cfg.base_url or cfg.auth_type == "oauth2":
            return super().base_for(spec, cfg)
        domain = cfg.settings.get("company_domain")
        if not isinstance(domain, str) or DOMAIN.fullmatch(domain) is None:
            raise ConnectorError("invalid_settings")
        return f"https://{domain}.pipedrive.com"

    def auth(self, cfg: ResolvedConfig) -> requests.auth.AuthBase:
        if cfg.auth_type == "oauth2":
            return _Token("Authorization", f"Bearer {cfg.credentials['access_token']}")
        return _Token("x-api-token", str(cfg.credentials["api_token"]))

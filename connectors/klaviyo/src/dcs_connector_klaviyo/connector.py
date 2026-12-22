"""Klaviyo (P4-T7l, ADR-0142): an account's profiles through Klaviyo's API.

What the connector relies on, from Klaviyo's developer documentation (the synthetic cassettes name it):

* **Signing in**: OAuth through the ``klaviyo`` provider (PKCE, which Klaviyo requires; ``profiles:read``), or a
  private API key (``pk_``) as ``Authorization: Klaviyo-API-Key <key>``. Every request names the API revision
  (``revision: 2026-10-15``) and asks for JSON:API.
* **Profiles** (``GET /api/profiles``): changed after the cursor (``filter=greater-than(updated,<cursor>)``; the
  endpoint offers no inclusive filter), sorted by ``updated``, 100 a page, the next at ``links.next``; only the
  attributes the template reads (``fields[profile]``). A JSON:API resource's attributes are written beside its ``id``.
  The endpoint allows 75 a second in bursts and 750 a minute.
* **Errors**: ``{"errors": [{"id", "code", "title", "detail", "source"}]}``; 401 a token or key Klaviyo refused, 403 a
  scope missing, 429 with ``Retry-After``. A check reads one profile.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any, ClassVar

import requests

from dcs_connector_sdk.rest import RestConnector, RestStream
from dcs_connector_sdk.types import ResolvedConfig

REVISION = "2026-10-15"
KEY = re.compile(r"pk_[A-Za-z0-9]{20,64}")
PROFILE_FIELDS = "email,phone_number,first_name,last_name,external_id,created,updated,location.country"


def flattened(resource: Mapping[str, Any]) -> Mapping[str, Any]:
    """A JSON:API resource as DCS keeps it: its ``id`` and type beside its attributes."""
    attributes = resource.get("attributes")
    if not isinstance(attributes, Mapping):
        raise ValueError("a resource without its attributes")
    return {"id": resource.get("id"), "type": resource.get("type"), **attributes}


class Klaviyo(RestConnector):
    id = "klaviyo"
    version = "1.0.0"
    BASE_URL = "https://a.klaviyo.com"
    START_SETTING = None
    CHECK = ("/api/profiles", {"page[size]": "1", "fields[profile]": "email"})
    STREAMS: ClassVar[Mapping[str, RestStream]] = {
        "profiles": RestStream(
            "/api/profiles",
            "data",
            {"type": "json_link", "next_url_path": "links.next"},
            params={
                "filter": "greater-than(updated,{start})",
                "sort": "updated",
                "page[size]": "100",
                "fields[profile]": PROFILE_FIELDS,
            },
            cursor_kind="datetime",
            param_format="iso",
            transform=flattened,
        ),
    }

    def auth(self, cfg: ResolvedConfig) -> requests.auth.AuthBase | None:
        return None

    def headers(self, cfg: ResolvedConfig) -> dict[str, str]:
        if cfg.auth_type == "oauth2":
            sign_in = f"Bearer {cfg.credentials.get('access_token', '')}"
        else:
            sign_in = f"Klaviyo-API-Key {cfg.credentials.get('api_key', '')}"
        return {"Authorization": sign_in, "revision": REVISION, "Accept": "application/vnd.api+json"}

    def settings_errors(self, cfg: ResolvedConfig) -> list[str]:
        errors = super().settings_errors(cfg)
        key = cfg.credentials.get("api_key")
        if key and KEY.fullmatch(key) is None:
            errors.append("/credentials/api_key: a Klaviyo private API key (pk_)")
        return errors

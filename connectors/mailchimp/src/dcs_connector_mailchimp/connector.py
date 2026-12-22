"""Mailchimp (P4-T7l, ADR-0142): an audience's members and the sent campaigns through the Marketing API.

What the connector relies on, from Mailchimp's developer documentation (the synthetic cassettes name it):

* **Signing in**: an API key, as Basic auth's password (any user name). A key ends with its account's data centre
  (``-us21``), and the API answers only there: ``https://us21.api.mailchimp.com/3.0``. Keys do not expire. (Mailchimp's
  OAuth gives tokens that never expire and finds the data centre through a metadata call: a later version.)
* **Lists**: ``count`` up to 1,000, the next page at ``offset`` until ``total_items`` (dlt's offset paginator).
  ``fields`` asks only for what the templates and the cursor read.
* **Members** of one audience (``/3.0/lists/<id>/members``: the ``audience_id`` setting, else the account's only
  audience): changed since the cursor (``since_last_changed``), oldest change first; the cursor is ``last_changed``.
  Every status, unsubscribed and cleaned too; names and phone from the merge fields ``FNAME``, ``LNAME``, ``PHONE``
  only.
* **Campaigns**: sent ones, since the cursor (``since_send_time``), oldest first; the cursor is ``send_time``; with
  each one's report summary.
* **Errors**: ``application/problem+json``; 401 a key Mailchimp refused, 404 an audience it does not have, 429 more
  than 10 connections at once. A check pings the API.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import replace
from typing import Any, ClassVar

import requests
from requests.auth import HTTPBasicAuth

from dcs_connector_sdk.rest import ConnectorError, RestConnector, RestStream
from dcs_connector_sdk.types import ResolvedConfig

KEY = re.compile(r"[0-9a-z]{32}-(us[0-9]{1,3})")  # Mailchimp writes 32 hex digits
AUDIENCE = re.compile(r"[0-9a-f]{10}")
PAGE = {
    "type": "offset",
    "limit": 1000,
    "limit_param": "count",
    "offset_param": "offset",
    "total_path": "total_items",
}
MEMBER_FIELDS = (
    "members.id,members.email_address,members.status,members.merge_fields.FNAME,members.merge_fields.LNAME,"
    "members.merge_fields.PHONE,members.timestamp_signup,members.timestamp_opt,members.last_changed,"
    "members.member_rating,members.location.country_code,total_items"
)
CAMPAIGN_FIELDS = (
    "campaigns.id,campaigns.web_id,campaigns.type,campaigns.status,campaigns.send_time,campaigns.create_time,"
    "campaigns.emails_sent,campaigns.recipients.list_id,campaigns.settings.subject_line,campaigns.settings.title,"
    "campaigns.report_summary,total_items"
)


def data_centre(key: Any) -> str | None:
    """The data centre a key names (``us21``), or ``None`` for something that is not a Mailchimp key."""
    found = KEY.fullmatch(str(key or "").strip())
    return found.group(1) if found else None


class Mailchimp(RestConnector):
    id = "mailchimp"
    version = "1.0.0"
    BASE_URL = "https://us1.api.mailchimp.com"  # a source's own is its key's data centre
    START_SETTING = None
    CHECK = ("/3.0/ping", {})
    STREAMS: ClassVar[Mapping[str, RestStream]] = {
        "members": RestStream(
            "/3.0/lists/{audience}/members",
            "members",
            PAGE,
            params={
                "since_last_changed": "{start}",
                "sort_field": "last_changed",
                "sort_dir": "ASC",
                "fields": MEMBER_FIELDS,
            },
            cursor_kind="datetime",
            param_format="iso",
        ),
        "campaigns": RestStream(
            "/3.0/campaigns",
            "campaigns",
            PAGE,
            params={
                "status": "sent",
                "since_send_time": "{start}",
                "sort_field": "send_time",
                "sort_dir": "ASC",
                "fields": CAMPAIGN_FIELDS,
            },
            cursor_kind="datetime",
            param_format="iso",
        ),
    }

    @classmethod
    def base_for(cls, spec: Any, cfg: ResolvedConfig) -> str:
        """The key's data centre (the simulator's address when the deployment sets one)."""
        if cfg.base_url:
            return cfg.base_url
        centre = data_centre(cfg.credentials.get("api_key"))
        if centre is None:
            raise ConnectorError("invalid_settings")
        return f"https://{centre}.api.mailchimp.com"

    def stream_for(self, cfg: ResolvedConfig, name: str) -> RestStream:
        """Members of the audience the settings name, else of the account's only audience."""
        rest = self.STREAMS[name]
        if name != "members":
            return rest
        audience = str(cfg.settings.get("audience_id") or "").strip()
        if not audience:
            found = self.call(
                cfg, "GET", "/3.0/lists", params={"fields": "lists.id,total_items", "count": "2"}
            ).json()
            lists = found.get("lists") if isinstance(found, Mapping) else None
            if not isinstance(lists, list) or not lists:
                raise ConnectorError("not_found")
            if len(lists) > 1:
                raise ConnectorError("invalid_settings")  # several audiences: the owner names one
            audience = str(lists[0].get("id") or "")
        if AUDIENCE.fullmatch(audience) is None:
            raise ConnectorError("invalid_settings")
        return replace(rest, path=rest.path.replace("{audience}", audience))

    def auth(self, cfg: ResolvedConfig) -> requests.auth.AuthBase:
        return HTTPBasicAuth("dcs", str(cfg.credentials.get("api_key", "")))

    def settings_errors(self, cfg: ResolvedConfig) -> list[str]:
        errors = super().settings_errors(cfg)
        key = cfg.credentials.get("api_key")
        if key and data_centre(key) is None:
            errors.append("/credentials/api_key: a Mailchimp API key (its data centre at the end: -us21)")
        return errors

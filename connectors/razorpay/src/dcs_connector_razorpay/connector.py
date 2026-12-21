"""Razorpay (P4-T7a, ADR-0119): payments, orders, refunds, settlements, invoices, customers and subscriptions.

What the connector relies on, from Razorpay's API reference (the synthetic cassettes name the page of each stream):

* **Signing in**: HTTP Basic with the key ID and key secret. A bad key is answered 401, or 400 with
  ``BAD_REQUEST_ERROR`` and "The api key provided is invalid": both are ``unauthorized``. A check reads one payment.
* **Collections**: ``{"entity": "collection", "count": n, "items": [...]}``, paged by ``count`` (at most 100) and
  ``skip``. No total comes back, so the read stops at the first empty page.
* **Increments**: ``from`` (Unix seconds, creation time) on every stream but customers, which Razorpay filters by
  nothing and which is read whole. The cursor is ``created_at``: a later change to an older record (a payment's status
  after a refund) arrives with the refund, or with a full refresh. ``to`` is not sent: Razorpay lists the newest first,
  so a record created during a read only pushes the records after it down a page, where the read meets one of them
  again (core loads by key, so it is updated, never doubled).
* **Invoices**: the reference lists only ``type``, ``receipt``, ``payment_id``, ``subscription_id`` and
  ``customer_id`` among its parameters, but its errors name ``from`` and ``to`` and its SDK samples send ``count``:
  the connector reads invoices as it reads the other collections, and a recorded cassette settles it (P4-Q1).
* **Subscriptions**: the reference allows ``plan_id``, ``from``, ``to``, ``count`` and ``skip`` and nothing more; the
  connector sends no other. Accounts without Razorpay Subscriptions do not choose the stream by default.
* **Webhooks** (1.1.0, ADR-0127): an event is ``{"entity": "event", "event": "payment.captured", "contains": [...],
  "payload": {"payment": {"entity": {...}}, ...}}``, signed with HMAC-SHA256 of the raw body under the secret the
  owner gave the webhook in Razorpay's dashboard (``X-Razorpay-Signature``, hex). Each entity in the payload is the
  object the API lists, so it becomes a record of its stream: a payment's later status reaches DCS with its event,
  not only with a full refresh. Customers have no events.
"""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from datetime import UTC, datetime
from typing import Any, ClassVar

import requests
from requests.auth import HTTPBasicAuth

from dcs_connector_sdk.rest import RestConnector, RestStream
from dcs_connector_sdk.types import CheckReason, ResolvedConfig

# Pages of 100 (Razorpay's largest), by count and skip, until a page comes back empty.
PAGES: dict[str, Any] = {
    "type": "offset",
    "limit": 100,
    "offset_param": "skip",
    "limit_param": "count",
    "total_path": None,
    "stop_after_empty_page": True,
}
INVALID_KEY = "The api key provided is invalid"  # the description of a 400 that means a bad key
# A webhook payload's entries, by the stream whose records they are.
EVENT_STREAMS = {
    "payment": "payments",
    "order": "orders",
    "refund": "refunds",
    "settlement": "settlements",
    "invoice": "invoices",
    "subscription": "subscriptions",
}
MAX_ERROR_BODY = 64 * 1024


def _since_created(path: str) -> RestStream:
    """A collection read from the cursor (``created_at``, Unix seconds) by ``from``."""
    return RestStream(
        path, "items", PAGES, params={"from": "{start}"}, cursor_kind="datetime", param_format="unix"
    )


class Razorpay(RestConnector):
    id = "razorpay"
    version = "1.1.0"
    BASE_URL = "https://api.razorpay.com"
    CHECK = ("/v1/payments", {"count": "1"})
    STREAMS: ClassVar[Mapping[str, RestStream]] = {
        "payments": _since_created("/v1/payments"),
        "orders": _since_created("/v1/orders"),
        "refunds": _since_created("/v1/refunds"),
        "settlements": _since_created("/v1/settlements"),
        "invoices": _since_created("/v1/invoices"),
        "customers": RestStream("/v1/customers", "items", PAGES),
        "subscriptions": _since_created("/v1/subscriptions"),
    }

    def auth(self, cfg: ResolvedConfig) -> requests.auth.AuthBase:
        return HTTPBasicAuth(str(cfg.credentials["key_id"]), str(cfg.credentials["key_secret"]))

    def reason_for(self, response: requests.Response) -> CheckReason:
        if response.status_code == 400 and _error_description(response) == INVALID_KEY:
            return "unauthorized"
        return super().reason_for(response)

    def webhook_records(self, event: Any) -> Iterator[tuple[str, Mapping[str, Any]]]:
        """Each entity of an event's payload, as a record of its stream (payments, refunds, ...)."""
        if not isinstance(event, Mapping) or event.get("entity") != "event":
            raise ValueError("not a Razorpay event")
        payload = event.get("payload")
        if not isinstance(payload, Mapping):
            raise ValueError("an event without a payload")
        for name, part in payload.items():
            stream = EVENT_STREAMS.get(name)
            if stream is None:
                continue  # an entity DCS does not read (a virtual account, a dispute, ...)
            entity = part.get("entity") if isinstance(part, Mapping) else None
            if not isinstance(entity, Mapping):
                raise ValueError("a payload entry without its entity")
            yield stream, entity

    def webhook_time(self, event: Any) -> datetime:
        """The event's ``created_at``, in Unix seconds."""
        at = event.get("created_at") if isinstance(event, Mapping) else None
        if not isinstance(at, int) or isinstance(at, bool) or at <= 0:
            raise ValueError("an event without its time")
        try:
            return datetime.fromtimestamp(at, UTC)
        except (OverflowError, OSError):
            raise ValueError("an event's time out of range") from None


def _error_description(response: requests.Response) -> str | None:
    """``error.description`` of a Razorpay error body, compared and never kept."""
    if len(response.content) > MAX_ERROR_BODY:
        return None
    try:
        doc = json.loads(response.content)
    except ValueError:
        return None
    error = doc.get("error") if isinstance(doc, dict) else None
    description = error.get("description") if isinstance(error, dict) else None
    return description if isinstance(description, str) else None

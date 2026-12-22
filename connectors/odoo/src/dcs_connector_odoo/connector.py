"""Odoo (P4-T7f, ADR-0134): partners, customer invoices, vendor bills, payments, products, sale orders and CRM leads.

What the connector relies on, from Odoo's external API documentation (18.0 and 19.0) and an Odoo 18 database recorded on
DCS's build server (the cassettes, ADR-0136):

* **Where and who**: the database's address the owner types (``url``: an Odoo Online, Odoo.sh or self-hosted
  instance, https only, behind the egress guard), the database's name, the user's login and an API key (Odoo 14 on;
  a key replaces the password). External API access needs an Odoo Online *Custom* plan; the catalog says so.
* **JSON-RPC** (``POST /jsonrpc``): ``common.authenticate(db, login, key, {})`` gives the user's ID (``false``: the
  key or login is refused, ``unauthorized``); ``object.execute_kw(db, uid, key, model, "search_read", [domain],
  {fields, offset, limit, order})`` reads records. Odoo answers ``{"result": ...}``, or ``{"error": ...}`` with HTTP
  200: an answer without ``result`` fails the stream. Odoo schedules ``/jsonrpc`` for removal in Odoo 22 and Odoo
  Online 21.1; its JSON-2 API (19.0 on) is a later version's (ADR-0134 §5).
* **Increments**: records changed since the cursor (``["write_date", ">=", ...]``, UTC as ``YYYY-MM-DD HH:MM:SS``),
  oldest first (``order: "write_date asc, id asc"``), 500 a page by ``offset`` until a page comes short
  (``OdooPages``). The cursor is ``write_date``. Archived partners, products and leads are read too. Partners are
  the customers and vendors (a ``customer_rank`` or ``supplier_rank`` above 0): a recorded database (ADR-0136) showed
  that the rest are Odoo's own (the company, its users, OdooBot, the public user and user templates), not parties.
* **Values**: a link is ``[id, "name"]`` (an object here, ``{"id", "name"}``) and an empty field ``false`` (null here,
  but for true booleans): ``odoo_record`` writes them so, and landing keeps the page as received. Each stream names
  the fields its template reads and no more.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable, Mapping
from typing import Any, ClassVar
from urllib.parse import urlsplit

import requests
from dlt.sources.helpers.rest_client.paginators import BasePaginator

from dcs_connector_sdk.rest import ConnectorError, RestConnector, RestStream
from dcs_connector_sdk.types import CheckResult, ResolvedConfig
from dcs_contracts.connector_spec import ConnectorSpec

PAGE = 500
ARCHIVED_TOO: list[Any] = ["|", ["active", "=", True], ["active", "=", False]]
# Each stream: its model, its domain, the fields it reads, and which of them are true booleans.
MODELS: dict[str, tuple[str, list[Any], tuple[str, ...], frozenset[str]]] = {
    "partners": ("res.partner", [*ARCHIVED_TOO, "|", ["customer_rank", ">", 0], ["supplier_rank", ">", 0]],
                 ("id", "name", "display_name", "is_company", "email", "phone", "mobile", "vat", "city", "zip",
                  "country_id", "customer_rank", "supplier_rank", "active", "create_date", "write_date"),
                 frozenset({"is_company", "active"})),
    "invoices": ("account.move", [["move_type", "=", "out_invoice"]],
                 ("id", "name", "move_type", "state", "payment_state", "partner_id", "invoice_date",
                  "invoice_date_due", "currency_id", "amount_untaxed", "amount_tax", "amount_total",
                  "amount_residual", "create_date", "write_date"),
                 frozenset()),
    "bills": ("account.move", [["move_type", "=", "in_invoice"]],
              ("id", "name", "move_type", "state", "payment_state", "partner_id", "invoice_date", "invoice_date_due",
               "currency_id", "amount_untaxed", "amount_tax", "amount_total", "amount_residual", "create_date",
               "write_date"),
              frozenset()),
    "payments": ("account.payment", [],
                 ("id", "name", "payment_type", "partner_type", "partner_id", "amount", "currency_id", "date", "state",
                  "create_date", "write_date"),
                 frozenset()),
    "products": ("product.product", ARCHIVED_TOO,
                 ("id", "name", "default_code", "type", "list_price", "standard_price", "categ_id", "active",
                  "create_date", "write_date"),
                 frozenset({"active"})),
    "sale_orders": ("sale.order", [],
                    ("id", "name", "partner_id", "date_order", "state", "amount_untaxed", "amount_tax", "amount_total",
                     "currency_id", "create_date", "write_date"),
                    frozenset()),
    "crm_leads": ("crm.lead", ARCHIVED_TOO,
                  ("id", "name", "type", "contact_name", "partner_name", "email_from", "phone", "stage_id", "active",
                   "create_date", "write_date"),
                  frozenset({"active"})),
}  # fmt: skip


def odoo_time(value: str | None) -> str | None:
    """An ISO 8601 UTC moment as Odoo writes one (``2026-01-05 04:30:00``), to the second."""
    return None if value is None else value[:19].replace("T", " ")


def odoo_record(booleans: frozenset[str]) -> Callable[[Mapping[str, Any]], Mapping[str, Any]]:
    """A record as DCS keeps it: a link ``[id, "name"]`` as ``{"id", "name"}``; ``false`` as null but for booleans."""

    def record(raw: Mapping[str, Any]) -> Mapping[str, Any]:
        out: dict[str, Any] = {}
        for key, value in raw.items():
            if value is False and key not in booleans:
                out[key] = None
            elif (
                isinstance(value, list)
                and len(value) == 2
                and isinstance(value[0], int)
                and isinstance(value[1], str)
            ):
                out[key] = {"id": value[0], "name": value[1]}
            else:
                out[key] = value
        return out

    return record


def rpc(service: str, method: str, args: list[Any]) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "method": "call",
        "id": 1,
        "params": {"service": service, "method": method, "args": args},
    }


class OdooPages(BasePaginator):
    """``search_read``'s pages: the next ``offset`` after the records this page gave, until one comes short."""

    def __init__(self) -> None:
        super().__init__()
        self.offset = 0

    def update_state(self, response: requests.Response, data: list[Any] | None = None) -> None:
        if not data or len(data) < PAGE:
            self._has_next_page = False
        else:
            self.offset += len(data)

    def update_request(self, request: Any) -> None:
        request.json["params"]["args"][6]["offset"] = self.offset


def _model(name: str) -> RestStream:
    return RestStream(
        "/jsonrpc",
        "result",
        OdooPages,
        cursor_kind="datetime",
        param_format="iso",
        method="POST",
        transform=odoo_record(MODELS[name][3]),
    )


class Odoo(RestConnector):
    id = "odoo"
    version = "1.0.0"
    BASE_URL = "https://www.odoo.com"  # a source's own is the database's address the owner types
    START_SETTING = None
    CHECK = ("/jsonrpc", {})
    STREAMS: ClassVar[Mapping[str, RestStream]] = {name: _model(name) for name in MODELS}

    @classmethod
    def base_for(cls, spec: ConnectorSpec, cfg: ResolvedConfig) -> str:
        """The database's address: an https address with a host (the simulator's when the deployment sets one)."""
        if cfg.base_url:
            return cfg.base_url
        url = cfg.settings.get("url")
        parts = urlsplit(url) if isinstance(url, str) else None
        if parts is None or parts.scheme != "https" or not parts.hostname or parts.query or parts.fragment:
            raise ConnectorError("invalid_settings")
        return str(url).rstrip("/")

    def auth(self, cfg: ResolvedConfig) -> requests.auth.AuthBase | None:
        return None  # the key goes in each call's arguments, as Odoo's external API takes it

    def uid(self, cfg: ResolvedConfig) -> int:
        """The user's ID, from ``common.authenticate``; a refused login or key is ``unauthorized``."""
        args = [cfg.settings["database"], cfg.settings["login"], cfg.credentials["api_key"], {}]
        doc = self.call(cfg, "POST", "/jsonrpc", json=rpc("common", "authenticate", args)).json()
        if not isinstance(doc, Mapping) or "result" not in doc:
            raise ValueError("an answer without a result")
        uid = doc["result"]
        if uid is False:
            raise ConnectorError("unauthorized")
        if not isinstance(uid, int) or isinstance(uid, bool) or uid <= 0:
            raise ValueError("a user ID that is not one")
        return uid

    def stream_for(self, cfg: ResolvedConfig, name: str) -> RestStream:
        model, domain, fields, _ = MODELS[name]
        head = [cfg.settings["database"], self.uid(cfg), cfg.credentials["api_key"], model, "search_read"]

        def body(start: str | None, end: str) -> Mapping[str, Any]:
            since = [["write_date", ">=", odoo_time(start)]] if start is not None else []
            kwargs = {"fields": list(fields), "offset": 0, "limit": PAGE, "order": "write_date asc, id asc"}
            return rpc("object", "execute_kw", [*head, [[*domain, *since]], kwargs])  # search_read(domain)

        return dataclasses.replace(self.STREAMS[name], body=body)

    def check(self, cfg: ResolvedConfig) -> CheckResult:
        """The login and key, by ``common.authenticate``."""
        if self.settings_errors(cfg):
            return CheckResult(False, "invalid_settings")
        try:
            self.uid(cfg)
        except ConnectorError as exc:
            return CheckResult(False, exc.reason)
        except (requests.ConnectionError, requests.Timeout):
            return CheckResult(False, "unreachable")
        except ValueError:
            return CheckResult(False, "vendor_error")
        return CheckResult(True)

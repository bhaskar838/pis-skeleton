"""PayPal (P4-T7g, ADR-0135): a business account's transactions.

What the connector relies on, from PayPal's REST API reference (the synthetic cassettes name its pages):

* **Signing in**: the business's own REST app, its client ID and secret, exchanged for an access token with the
  client-credentials grant (``POST /v1/oauth2/token``, Basic auth) the first time a request needs one, and again when
  it lapses (``expires_in``); the token is a bearer token. The app needs the transaction search scope
  (``https://uri.paypal.com/services/reporting/search/read``): without it PayPal answers 403 (``forbidden``). Live or
  sandbox, as the owner says (``environment``). A check gets a token.
* **Transaction search** (``GET /v1/reporting/transactions``): ``start_date`` and ``end_date`` (RFC 3339) at most 31
  days apart, ``fields=transaction_info,payer_info``, 500 a page by ``page`` up to ``total_pages``
  (``TransactionWindows`` walks the range window by window). Only balance-affecting records, where a transaction's ID
  is unique. PayPal keeps three years and shows a transaction up to three hours after it happens.
* **Increments**: from the cursor (``transaction_info.transaction_updated_date``) to the sync's start; a first sync
  from three years back. A transaction updated later (refunded, reversed) is read again with its new state.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any, ClassVar

import requests
from dlt.sources.helpers.rest_client.paginators import BasePaginator

from dcs_connector_sdk.rest import REQUEST_TIMEOUT_S, ConnectorError, RestConnector, RestStream
from dcs_connector_sdk.types import CheckResult, ResolvedConfig
from dcs_contracts.connector_spec import ConnectorSpec

HOSTS = {"live": "https://api-m.paypal.com", "sandbox": "https://api-m.sandbox.paypal.com"}
WINDOW = timedelta(days=31)
HISTORY = timedelta(days=3 * 365)
PAGE_SIZE = "500"


def _instant(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def _rfc3339(moment: datetime) -> str:
    return moment.astimezone(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


class TransactionWindows(BasePaginator):
    """The search's range, 31 days a window, each window page by page up to its ``total_pages``."""

    def __init__(self) -> None:
        super().__init__()
        self.begin = self.until = self.window_end = datetime.min.replace(tzinfo=UTC)
        self.page = 1

    def _write(self, request: Any) -> None:
        request.params["start_date"] = _rfc3339(self.begin)
        request.params["end_date"] = _rfc3339(self.window_end)
        request.params["page"] = str(self.page)

    def init_request(self, request: Any) -> None:
        self.begin = _instant(str(request.params["start_date"]))
        self.until = _instant(str(request.params["end_date"]))
        self.window_end = min(self.begin + WINDOW, self.until)
        self._write(request)

    def update_state(self, response: requests.Response, data: list[Any] | None = None) -> None:
        doc = response.json()
        pages = doc.get("total_pages") if isinstance(doc, Mapping) else None
        if not isinstance(pages, int) or isinstance(pages, bool):
            raise ValueError("a search answer without total_pages")
        if self.page < pages:
            self.page += 1
        elif self.window_end < self.until:
            self.begin, self.page = self.window_end, 1
            self.window_end = min(self.begin + WINDOW, self.until)
        else:
            self._has_next_page = False

    def update_request(self, request: Any) -> None:
        self._write(request)


def search_range(start: str | None, end: str) -> Mapping[str, str]:
    """The whole range to search: from the cursor (else three years back) to the sync's start."""
    until = _instant(end)
    begin = _instant(start) if start is not None else until - HISTORY
    return {"start_date": _rfc3339(begin), "end_date": _rfc3339(until)}


class _Token(requests.auth.AuthBase):
    """A bearer token from the client-credentials grant, got when first needed and again when it lapses."""

    def __init__(
        self, connector: PayPal, cfg: ResolvedConfig, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self.connector, self.cfg, self.clock = connector, cfg, clock
        self.token: str | None = None
        self.expires = 0.0

    def fresh(self) -> str:
        if self.token is None or self.clock() >= self.expires:
            self.token, lifetime = self.connector.grant(self.cfg)
            self.expires = self.clock() + max(lifetime - 60, 0)
        return self.token

    def __call__(self, r: requests.PreparedRequest) -> requests.PreparedRequest:
        r.headers["Authorization"] = f"Bearer {self.fresh()}"
        return r

    def __repr__(self) -> str:
        return "_Token(...)"


class PayPal(RestConnector):
    id = "paypal"
    version = "1.0.0"
    BASE_URL = "https://api-m.paypal.com"
    START_SETTING = None
    CHECK = ("/v1/oauth2/token", {})
    STREAMS: ClassVar[Mapping[str, RestStream]] = {
        "transactions": RestStream(
            "/v1/reporting/transactions",
            "transaction_details",
            TransactionWindows,
            params={
                "fields": "transaction_info,payer_info",
                "page_size": PAGE_SIZE,
                "balance_affecting_records_only": "Y",
            },
            cursor_kind="datetime",
            param_format="iso",
            query=search_range,
        ),
    }

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._tokens: dict[int, _Token] = {}

    @classmethod
    def base_for(cls, spec: ConnectorSpec, cfg: ResolvedConfig) -> str:
        """Live or sandbox, as the owner says (the simulator's when the deployment sets one)."""
        if cfg.base_url:
            return cfg.base_url
        host = HOSTS.get(str(cfg.settings.get("environment") or "live"))
        if host is None:
            raise ConnectorError("invalid_settings")
        return host

    def grant(self, cfg: ResolvedConfig) -> tuple[str, float]:
        """An access token for the app, and how many seconds it lasts."""
        response = self.session.post(
            self._url(cfg, "/v1/oauth2/token"),
            data={"grant_type": "client_credentials"},
            auth=(str(cfg.credentials["client_id"]), str(cfg.credentials["client_secret"])),
            timeout=REQUEST_TIMEOUT_S,
        )
        if response.status_code >= 400:
            raise ConnectorError(self.reason_for(response), status=response.status_code)
        doc = response.json()
        token, lifetime = doc.get("access_token"), doc.get("expires_in")
        if not isinstance(token, str) or not token or not isinstance(lifetime, int | float):
            raise ValueError("a token answer without a token")
        return token, float(lifetime)

    def auth(self, cfg: ResolvedConfig) -> requests.auth.AuthBase:
        return self._tokens.setdefault(id(cfg), _Token(self, cfg))

    def check(self, cfg: ResolvedConfig) -> CheckResult:
        """The app's credentials, by getting a token."""
        if self.settings_errors(cfg):
            return CheckResult(False, "invalid_settings")
        try:
            self.grant(cfg)
        except ConnectorError as exc:
            return CheckResult(False, exc.reason)
        except (requests.ConnectionError, requests.Timeout):
            return CheckResult(False, "unreachable")
        except ValueError:
            return CheckResult(False, "vendor_error")
        return CheckResult(True)

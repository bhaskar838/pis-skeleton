"""``Warehouse``: a ``TableConnector`` over a cloud warehouse's own REST API (BigQuery, Snowflake; ADR-0173).

A warehouse has no driver and no socket of its own: every request goes through the ``requests`` session the acquire
worker guards, as an API connector's does (``rest``), to ``base_for``'s address and the hosts in ``HOSTS``. What it is
asked is still only what ``statements`` builds: ``Rendered`` is one of those ``SELECT``s in the warehouse's own dialect,
its values beside it, never in its text.

A warehouse charges its owner for what it is asked, so nothing is asked twice: a table that has not changed is left
alone (``OpenTable.mark``), and what a statement may cost is bounded by the engine's package.
"""

from __future__ import annotations

import base64
import hashlib
from collections.abc import Callable, Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Any, ClassVar

import requests
from joserfc import jwt
from joserfc.errors import JoseError
from joserfc.jwk import RSAKey
from sqlalchemy.engine.default import DefaultDialect
from sqlalchemy.sql import Select
from sqlalchemy.sql.compiler import IdentifierPreparer, SQLCompiler

from dcs_connector_sdk.rest import REQUEST_TIMEOUT_S, ConnectorError, _reason_for, quiet_dlt
from dcs_connector_sdk.sql.base import DEFAULT_LIMITS, TableConnector, Target, now
from dcs_connector_sdk.sql.reading import Limits
from dcs_connector_sdk.types import CheckReason, ResolvedConfig
from dcs_contracts.connector_spec import ConnectorSpec

# When a loader last wrote the row (Fivetran, Airbyte, Stitch, Segment's warehouses): what a warehouse's table has for
# "last changed" where its rows come from another system
LOADED_AT = frozenset(
    {"_fivetran_synced", "_airbyte_extracted_at", "_airbyte_emitted_at", "_sdc_batched_at", "uuid_ts"}
)


# ------------------------------------------------------------------------------------------------------- statements
class Quoted(IdentifierPreparer):
    """Every name in quotes: a warehouse's own words and a column's never meet."""

    def _requires_quotes(self, value: str) -> bool:
        return True


class WarehouseCompiler(SQLCompiler):
    """A statement's values stand in it as ``placeholder`` writes them."""

    def placeholder(self, name: str, type_: Any) -> str:
        raise NotImplementedError

    def visit_bindparam(self, bindparam: Any, *args: Any, **kw: Any) -> str:
        name = f"p{len(self.binds)}"
        self.binds[name] = bindparam
        return self.placeholder(name, bindparam.type)

    def limit_clause(self, select: Any, **kw: Any) -> str:
        return f"\n LIMIT {int(select._limit)}"  # a whole number of ours, written out: it is no owner's value


@dataclass(frozen=True)
class Rendered:
    """A statement as a warehouse reads it: its text and, in the order they appear, its values with their columns'
    types (as declared)."""

    text: str
    values: tuple[tuple[str, Any, Any], ...]  # the value's name in the text, its type, the value


def render(statement: Select[Any], dialect: DefaultDialect) -> Rendered:
    compiled = statement.compile(dialect=dialect)
    return Rendered(str(compiled), tuple((n, b.type, b.value) for n, b in compiled.binds.items()))


# ---------------------------------------------------------------------------------------------------------- signing in
def signed(private_key: str, claims: Mapping[str, Any]) -> str:
    """``claims`` as a JWT signed with an RSA key (RS256), which the key's owner keeps the public half of: what a
    warehouse takes for a sign-in. ``ConnectorError("invalid_settings")`` for anything but an RSA private key."""
    return jwt.encode({"alg": "RS256", "typ": "JWT"}, dict(claims), _rsa(private_key), algorithms=["RS256"])


def fingerprint(private_key: str) -> str:
    """What names an RSA key by its public half (``SHA256:...``): Snowflake shows it as ``RSA_PUBLIC_KEY_FP``."""
    spki = _rsa(private_key).as_der(private=False)
    return "SHA256:" + base64.b64encode(hashlib.sha256(spki).digest()).decode()


def _rsa(private_key: str) -> RSAKey:
    try:
        key = RSAKey.import_key(private_key)
    except (JoseError, ValueError):
        raise ConnectorError("invalid_settings") from None
    if not key.is_private:
        raise ConnectorError("invalid_settings")
    return key


# -------------------------------------------------------------------------------------------------------- the connector
@contextmanager
def documented() -> Iterator[None]:
    """An answer that is not what the vendor documents is the vendor's fault, not ours."""
    try:
        yield
    except (KeyError, IndexError, TypeError, ValueError, AttributeError, OverflowError):
        raise ConnectorError("vendor_error") from None


def _no_server(cfg: ResolvedConfig) -> AbstractContextManager[Target]:
    """A warehouse shows its vendor's certificate: there is none of the owner's to look at."""
    raise ConnectorError("invalid_settings")


class Warehouse(TableConnector):
    BASE_URL: ClassVar[str] = ""  # the vendor's; "" where each account has its own (``base_for``)
    HOSTS: ClassVar[tuple[str, ...]] = ()  # beside ``base_for``'s: where the vendor signs a key in
    FAILURES = (requests.RequestException,)

    def __init__(
        self,
        session: requests.Session,
        *,
        clock: Callable[[], datetime] = now,
        limits: Limits = DEFAULT_LIMITS,
    ) -> None:
        super().__init__(_no_server, clock=clock, limits=limits)
        self.session = session
        quiet_dlt()

    @classmethod
    def base_for(cls, spec: ConnectorSpec, cfg: ResolvedConfig) -> str:
        """Where this source's requests go: the simulator's address when set, else the vendor's."""
        return cfg.base_url or cls.BASE_URL

    def headers(self, cfg: ResolvedConfig) -> Mapping[str, str]:
        """What signs a request in."""
        raise NotImplementedError

    def answer_status(self, response: requests.Response) -> int:
        """The status an answer means, as ``RestConnector.answer_status``: a 429 is waited out and asked again."""
        return response.status_code

    def _respond(self, response: requests.Response, *args: Any, **kwargs: Any) -> None:
        response.status_code = self.answer_status(response)

    def answered(self, response: requests.Response) -> CheckReason:
        """The reason of an answer that is an error, from the vendor's own code: its words never leave here."""
        return _reason_for(response.status_code)

    def call(self, cfg: ResolvedConfig, method: str, path: str, **kw: Any) -> requests.Response:
        """One request, signed in; ``ConnectorError`` for an answer that is an error."""
        url = self.base_for(self.spec(), cfg).rstrip("/") + path
        headers = {**self.headers(cfg), **kw.pop("headers", {})}
        hooks = {"response": self._respond}
        response = self.session.request(
            method, url, headers=headers, hooks=hooks, timeout=REQUEST_TIMEOUT_S, **kw
        )
        if response.status_code >= 400:
            raise ConnectorError(self.answered(response), status=response.status_code)
        return response

    def ask(self, cfg: ResolvedConfig, method: str, path: str, **kw: Any) -> dict[str, Any]:
        """``call``, for an answer that is a JSON object."""
        try:
            answer = self.call(cfg, method, path, **kw).json()
        except requests.exceptions.JSONDecodeError:
            raise ConnectorError("vendor_error") from None
        if not isinstance(answer, dict):
            raise ConnectorError("vendor_error")
        return answer

    def reason_for(self, exc: requests.RequestException) -> CheckReason:
        return "timed_out" if isinstance(exc, requests.ReadTimeout) else "unreachable"


__all__ = [
    "LOADED_AT",
    "Quoted",
    "Rendered",
    "Warehouse",
    "WarehouseCompiler",
    "documented",
    "fingerprint",
    "render",
    "signed",
]

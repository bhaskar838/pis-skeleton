"""``TableConnector``: §5.4's interface for a source whose streams are the tables found in it (ADR-0152, ADR-0172).

``DatabaseConnector`` (``connector.py``) is the one over a SQL engine and its driver. Engines that are not reached that
way (MongoDB, the warehouses' REST APIs) give the same three things themselves: ``probe`` (sign in and ask nothing
else), ``find`` (what there is to read) and ``opened`` (one table, open to be read); how a table is read is
``reading``'s, for all of them.

Whatever goes wrong leaves here as a ``ConnectorError`` with a reason code: an engine's words can echo a value."""

from __future__ import annotations

import importlib.resources
import json
import socket
import ssl
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, ClassVar, Literal

from dcs_connector_sdk.rest import ConnectorError
from dcs_connector_sdk.sql.discovery import Discovery
from dcs_connector_sdk.sql.reading import Limits, OpenTable, TableReader
from dcs_connector_sdk.state import StreamState
from dcs_connector_sdk.types import (
    CheckReason,
    CheckResult,
    Event,
    ResolvedConfig,
    StreamDescriptor,
    StreamSelection,
)
from dcs_contracts.connector_spec import (
    ConnectorSpec,
    credential_errors,
    generated_auth,
    oauth_auth,
    settings_errors,
    validate_spec,
)


@dataclass(frozen=True)
class Tls:
    """How a connection is protected (ADR-0166): ``verify`` against public CAs, or against ``ca_file``: the CA the owner
    uploaded, or, with ``pinned_sha256``, the one certificate they pinned. ``none`` only inside an SSH tunnel.

    ``check_name`` False (a pinned certificate, a CA that signs this server alone) goes with the owner's file only:
    against public CAs it would accept anybody's server."""

    mode: Literal["verify", "none"] = "verify"
    ca_file: str | None = None
    pinned_sha256: str | None = None
    check_name: bool = True

    def __post_init__(self) -> None:
        if self.ca_file is None and (self.pinned_sha256 is not None or not self.check_name):
            raise ValueError(
                "a pinned certificate, or a name left unchecked, needs the owner's own certificate"
            )
        if self.mode == "none" and self.ca_file is not None:
            raise ValueError("a connection without TLS verifies no certificate")


@dataclass(frozen=True)
class Target:
    """Where the driver connects: ``address`` (checked by the guard, or a tunnel's local end) and ``port``, while TLS
    verifies ``host``."""

    host: str
    address: str
    port: int
    tls: Tls = Tls()


Reach = Callable[[ResolvedConfig], AbstractContextManager[Target]]

DEFAULT_LIMITS = Limits()


def now() -> datetime:
    return datetime.now(UTC)


class TableConnector:
    id: ClassVar[str]
    version: ClassVar[str]
    SPEC_DOC: ClassVar[Mapping[str, Any] | None] = None  # else spec.json beside the subclass's module
    # Whether the driver can be held to a certificate another CA signed; else only to one that signed itself
    PINS_ANY: ClassVar[bool] = False
    # Where a source that names no port is reached: at what a DNS service record of the host says, else at this port
    DEFAULT_PORT: ClassVar[int | None] = None
    SERVICE: ClassVar[str | None] = None  # the record's service and protocol: _mongodb._tcp
    DOCUMENTS: ClassVar[bool] = (
        False  # its records nest: objects and lists, whose leaves are ``values.Scalar``
    )
    FAILURES: ClassVar[
        tuple[type[Exception], ...]
    ] = ()  # the engine's own errors, which ``reason_for`` reads

    def __init__(
        self, reach: Reach, *, clock: Callable[[], datetime] = now, limits: Limits = DEFAULT_LIMITS
    ) -> None:
        self.reach, self.clock, self.limits = reach, clock, limits
        self._spec: ConnectorSpec | None = None

    # -- what an engine gives ------------------------------------------------------------------------------------

    def probe(self, cfg: ResolvedConfig) -> None:
        """Signs in and asks for nothing of the owner's."""
        raise NotImplementedError

    def find(self, cfg: ResolvedConfig) -> Discovery:
        raise NotImplementedError

    def opened(self, cfg: ResolvedConfig, selection: StreamSelection) -> AbstractContextManager[OpenTable]:
        """``selection``'s table; ``ConnectorError("not_found")`` when it is not there."""
        raise NotImplementedError

    def reason_for(self, exc: Any) -> CheckReason:
        """Why a check or read failed, from one of ``FAILURES``; never its message."""
        raise NotImplementedError

    def before_tls(self, sock: socket.socket) -> None:
        """What the engine's protocol says on a new connection before TLS begins on it, when ``server_certificate``
        looks at the server's certificate; ``ConnectorError("tls_failed")`` when the server offers none."""

    # -- the interface -------------------------------------------------------------------------------------------

    def spec(self) -> ConnectorSpec:
        if self._spec is None:
            doc = self.SPEC_DOC
            if doc is None:
                package = type(self).__module__.rsplit(".", 1)[0]
                doc = json.loads(importlib.resources.files(package).joinpath("spec.json").read_text("utf-8"))
            spec = validate_spec(doc)
            if "database" not in spec:
                raise ValueError("a database connector's spec has a database block")
            self._spec = spec
        return self._spec

    def settings_errors(self, cfg: ResolvedConfig) -> list[str]:
        """What the source's settings and credentials break in the spec (paths and rules, never values)."""
        spec = self.spec()
        errors = settings_errors(spec, dict(cfg.settings))
        if cfg.auth_type == "generated_key_pair" and generated_auth(spec) is not None:
            if not cfg.credentials.get("private_key"):
                errors.append("/credentials/private_key: required")
            return errors
        if cfg.auth_type == "oauth2" and oauth_auth(spec) is not None:  # a warehouse's (ADR-0173)
            if not cfg.credentials.get("access_token"):
                errors.append("/credentials/access_token: required")
            return errors
        return errors + credential_errors(spec, cfg.auth_type, dict(cfg.credentials))

    def check(self, cfg: ResolvedConfig) -> CheckResult:
        if self.settings_errors(cfg):
            return CheckResult(False, "invalid_settings")
        try:
            self.probe(cfg)
        except ConnectorError as exc:
            return CheckResult(False, exc.reason)
        except self.FAILURES as exc:
            return CheckResult(False, self.reason_for(exc))
        return CheckResult(True)

    def server_certificate(self, cfg: ResolvedConfig) -> bytes:
        """The certificate the server shows now, unverified, in DER: what its owner compares with their server's own
        before pinning it. Nothing is sent but the protocol's greeting: no user, no password (ADR-0166)."""
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE  # looked at, never trusted: this connection carries nothing
        with self.reach(cfg) as target:
            place = (target.address, target.port)
            try:
                with socket.create_connection(place, timeout=self.limits.connect_timeout_s) as sock:
                    self.before_tls(sock)
                    with context.wrap_socket(sock, server_hostname=target.host) as secured:
                        found = secured.getpeercert(binary_form=True)
            except ssl.SSLError:
                raise ConnectorError("tls_failed") from None
            except OSError:  # a timeout too
                raise ConnectorError("unreachable") from None
        if not found:
            raise ConnectorError("tls_failed")
        return found

    def tables(self, cfg: ResolvedConfig) -> Discovery:
        try:
            return self.find(cfg)
        except self.FAILURES as exc:
            raise ConnectorError(self.reason_for(exc)) from None

    def discover(self, cfg: ResolvedConfig) -> list[StreamDescriptor]:
        return list(self.tables(cfg).tables)

    def read(
        self, cfg: ResolvedConfig, streams: Sequence[StreamSelection], state: Mapping[str, StreamState]
    ) -> Iterator[Event]:
        if self.settings_errors(cfg):
            raise ConnectorError("invalid_settings")
        for selection in streams:
            try:
                with self.opened(cfg, selection) as table:
                    reader = TableReader(table, selection, self.limits, self.clock)
                    yield from reader.read(state.get(selection.name))
            except ConnectorError as exc:
                raise ConnectorError(exc.reason, stream=selection.name) from None
            except self.FAILURES as exc:
                raise ConnectorError(self.reason_for(exc), stream=selection.name) from None


__all__ = ["DEFAULT_LIMITS", "Reach", "TableConnector", "Target", "Tls", "now"]

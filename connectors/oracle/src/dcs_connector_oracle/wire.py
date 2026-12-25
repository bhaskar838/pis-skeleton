"""How python-oracledb's connection leaves this machine (ADR-0185 §2).

The driver takes an address and opens its own socket; it cannot be handed one. It also goes wherever the server tells it
to: a listener may answer ``REDIRECT``, and an address nobody checked would then be connected to with DCS's rights on
its network. And while it signs in it waits for a silent server without end.

So the ``socket`` module its network code uses is replaced here by ``Sockets``, which opens one connection for each
``way`` a session sets, to the address the acquire worker's guard checked, and no second. Its waits end. Everything else
is Python's own ``socket``. TLS is made by ``Trust``, the context ``tls_context`` built, for the name the owner typed:
the driver turns a context's own check of the name off, and checks it another way.
"""

from __future__ import annotations

import socket
import ssl
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from oracledb import thin_impl  # type: ignore[attr-defined]

from dcs_connector_sdk.sql.base import Target
from dcs_connector_sdk.sql.tls import tls_context


class RedirectedError(OSError):
    """The server sent DCS on to another address."""


@dataclass
class Way:
    target: Target
    patience_s: float  # how long the server may be silent while DCS signs in
    opened: int = 0


_way: ContextVar[Way | None] = ContextVar("dcs_oracle_way", default=None)


def _patient(seconds: float | None) -> float | None:
    """The driver's "no limit" is a limit too, while a way is set."""
    way = _way.get()
    return way.patience_s if seconds is None and way is not None else seconds


class _Socket(socket.socket):
    def settimeout(self, value: float | None) -> None:
        super().settimeout(_patient(value))


class _Secured(ssl.SSLSocket):
    def settimeout(self, value: float | None) -> None:
        super().settimeout(_patient(value))


class Sockets:
    """Stands where the driver looks for the module ``socket``."""

    socket = _Socket

    def __getattr__(self, name: str) -> Any:
        return getattr(socket, name)

    def create_connection(self, address: Any, timeout: float | None = None, *_: Any, **__: Any) -> _Socket:
        way = _way.get()
        if way is None:
            raise PermissionError("no address was checked for this connection")
        if way.opened:
            raise RedirectedError
        way.opened += 1
        found = socket.create_connection((way.target.address, way.target.port), way.patience_s)
        found.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        mine = _Socket(found.family, found.type, found.proto, found.detach())
        mine.settimeout(timeout)
        return mine


class Trust:
    """What the driver takes for an ``ssl.SSLContext``: the owner's rules, whatever it asks for."""

    check_hostname = False  # it sets this one

    def __init__(self, target: Target) -> None:
        self._host, self._context = target.host, tls_context(target.tls)
        held = self._context.sslsocket_class  # one that compares a pinned certificate, or Python's own
        self._context.sslsocket_class = (
            type("Held", (_Secured, held), {}) if held is not ssl.SSLSocket else _Secured
        )

    def __getattr__(self, name: str) -> Any:
        return getattr(self._context, name)

    def wrap_socket(self, sock: socket.socket, *_: Any, **__: Any) -> ssl.SSLSocket:
        return self._context.wrap_socket(sock, server_hostname=self._host)


@contextmanager
def way(target: Target, patience_s: float) -> Iterator[None]:
    """While a connection to ``target`` is made: the only one the driver may open."""
    before = _way.set(Way(target, patience_s))
    try:
        yield
    finally:
        _way.reset(before)


thin_impl.socket = Sockets()

__all__ = ["RedirectedError", "Sockets", "Trust", "way"]

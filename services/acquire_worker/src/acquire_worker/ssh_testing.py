"""An SSH server for tests (ADR-0175): the owner's bastion, in a thread of its own. It keeps to the ``authorized_keys``
lines it is given, the ``permitopen`` in them included, reaches the machines behind it by names only it knows, and
remembers who asked for what. ``services/acquire_worker/tests/test_openssh.py`` asks the same of a real OpenSSH server.
"""

from __future__ import annotations

import asyncio
import hashlib
import socket
import threading
from collections.abc import AsyncIterator, Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, asynccontextmanager, contextmanager, suppress
from dataclasses import dataclass, field
from typing import Any

import asyncssh
from anyio.from_thread import start_blocking_portal

from dcs_connector_sdk.rest import ConnectorError
from dcs_connector_sdk.sql.base import Target

HERE = "127.0.0.1"


# --------------------------------------------------------------------------------- what stands behind it, and a driver
@contextmanager
def served(answer: Callable[[socket.socket], None]) -> Iterator[int]:
    """Something behind the bastion that speaks TCP."""
    with socket.create_server((HERE, 0)) as server:

        def run() -> None:
            while True:
                try:
                    conn, _ = server.accept()
                except OSError:
                    return
                threading.Thread(target=lambda c=conn: _one(c, answer), daemon=True).start()

        threading.Thread(target=run, daemon=True).start()
        yield server.getsockname()[1]


def _one(conn: socket.socket, answer: Callable[[socket.socket], None]) -> None:
    with conn, suppress(OSError):
        answer(conn)


def digest(conn: socket.socket) -> None:
    """Reads until the other side has said everything, then says what it was: a half-closed connection."""
    seen = hashlib.sha256()
    while chunk := conn.recv(65_536):
        seen.update(chunk)
    conn.sendall(seen.digest())


def ask(target: Target, data: bytes) -> bytes:
    with socket.create_connection((target.address, target.port), timeout=10) as conn:
        conn.sendall(data)
        conn.shutdown(socket.SHUT_WR)
        said = b""
        while chunk := conn.recv(65_536):
            said += chunk
    if not said:
        raise ConnectionResetError("closed without a word")
    return said


def reason(
    way: AbstractContextManager[Target], use: Callable[[Target], Any] = lambda t: ask(t, b"x")
) -> str | None:
    """Why nothing came of using the tunnel; None: something did."""
    try:
        with way as target:
            use(target)
    except ConnectorError as exc:
        if exc.__cause__ is not None:  # the library's words would go along with the code
            raise
        return exc.reason
    return None


# ---------------------------------------------------------------------------------------------------- the server
def new_host_key(algorithm: str = "ssh-ed25519") -> asyncssh.SSHKey:
    return asyncssh.generate_private_key(algorithm)


def line_of(key: asyncssh.SSHKey) -> str:
    """The public half as one OpenSSH line, as DCS keeps a confirmed host key."""
    return key.export_public_key().decode("ascii").strip()


@dataclass
class Bastion:
    host_keys: Sequence[asyncssh.SSHKey]
    authorized: str  # authorized_keys, whoever signs in
    behind: Mapping[
        tuple[str, int], int
    ]  # a name and port as the owner knows it: the port of this machine it is
    port: int = 0
    users: list[str] = field(default_factory=list)  # who began to sign in
    asked: list[tuple[str, int]] = field(default_factory=list)  # where they asked to be let through to
    signed_in: int = 0
    silent: bool = False  # a place behind it that never answers
    connections: list[asyncssh.SSHServerConnection] = field(default_factory=list)


class _Gate(asyncssh.SSHServer):
    def __init__(self, bastion: Bastion) -> None:
        self.bastion = bastion
        self.conn: asyncssh.SSHServerConnection | None = None

    def connection_made(self, conn: asyncssh.SSHServerConnection) -> None:
        self.conn = conn
        self.bastion.connections.append(conn)

    def begin_auth(self, username: str) -> bool:
        self.bastion.users.append(username)
        return True

    def auth_completed(self) -> None:
        self.bastion.signed_in += 1

    def connection_requested(self, dest_host: str, dest_port: int, orig_host: str, orig_port: int) -> Any:
        self.bastion.asked.append((dest_host, dest_port))
        if self.bastion.silent:
            return asyncio.sleep(3600)
        port = self.bastion.behind.get((dest_host, dest_port))
        if port is None:
            raise asyncssh.ChannelOpenError(asyncssh.OPEN_CONNECT_FAILED, "Name or service not known")
        assert self.conn is not None  # noqa: S101 - a connection asks
        return self.conn.forward_connection(HERE, port)


@asynccontextmanager
async def _listening(bastion: Bastion) -> AsyncIterator[None]:
    server = await asyncssh.listen(
        HERE,
        0,
        config=None,
        server_factory=lambda: _Gate(bastion),
        server_host_keys=list(bastion.host_keys),
        authorized_client_keys=asyncssh.import_authorized_keys(bastion.authorized),
        gss_host=None,
    )
    bastion.port = server.sockets[0].getsockname()[1]
    try:
        yield
    finally:
        server.close()
        for conn in bastion.connections:
            conn.abort()


@contextmanager
def bastion(
    authorized: str,
    behind: Mapping[tuple[str, int], int] | None = None,
    host_keys: Sequence[asyncssh.SSHKey] | None = None,
) -> Iterator[Bastion]:
    this = Bastion(host_keys or [new_host_key()], authorized, behind or {})
    with (
        start_blocking_portal(name="bastion") as portal,
        portal.wrap_async_context_manager(_listening(this)),
    ):
        yield this

"""An SSH tunnel to a database its owner keeps off the internet (P5-T2b, ADR-0175).

The owner has a server that takes SSH from outside (a bastion) and from which their database can be reached. DCS signs
in there with a key pair of the source's own, whose private half never leaves this service, and asks for one thing: a
connection to the database's address. The database's driver connects to this end of it, a port of this machine that
stands only while the connector's session lasts.

* **The server is known by the host key its owner confirmed**, compared when SSH's own key exchange ends and before DCS
  says who it is. Without one confirmed DCS does not sign in; with another shown it stops (``ssh_host_key_changed``).
* **The server itself is reached as a database is**: its name resolved once, every address public, the socket opened to
  a checked address (``egress``). Where the database is, the server at the other end resolves; that may be private.
* **Nothing else is offered or taken**: public key sign-in with that one key, no agent, no password, no configuration
  file of this machine, no shell, and no connection the server would open towards DCS.

Failures are reason codes, never the server's words. The SSH library's own log is kept at warnings: it names hosts and
users.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator, Iterator, Sequence
from dataclasses import dataclass, field
from typing import Any, Final

import asyncssh
from anyio.from_thread import start_blocking_portal

from acquire_worker.egress import EgressPolicy, Resolver, resolve, trusting
from acquire_worker.sources import SourceSsh, SourceTls
from dcs_connector_sdk.rest import ConnectorError
from dcs_connector_sdk.sql.base import Reach, Target
from dcs_connector_sdk.types import CheckReason, ResolvedConfig
from dcs_contracts.connector_spec import ConnectorSpec

logging.getLogger("asyncssh").setLevel(logging.WARNING)

HERE: Final = "127.0.0.1"
CHUNK: Final = 64 * 1024
KEEPALIVE_S: Final = 15  # an office's router forgets a silent connection, and a long query is silent
KEEPALIVES: Final = 4  # unanswered, one after another: the server is gone
# A host key's, the best first. SHA-1 signatures (``ssh-rsa``) and DSA are not taken.
ALGORITHMS: Final = (
    "ssh-ed25519",
    "ecdsa-sha2-nistp256",
    "ecdsa-sha2-nistp384",
    "ecdsa-sha2-nistp521",
    "rsa-sha2-512",
    "rsa-sha2-256",
)


def algorithms(confirmed: asyncssh.SSHKey) -> list[str]:
    """What DCS asks the server to sign with: the confirmed key's own first, since a server has a key of each kind and
    shows the one asked for; then the rest, so that one without it shows what it has instead."""
    kind = confirmed.get_algorithm()
    own = [a for a in ALGORITHMS if a == kind or (kind == "ssh-rsa" and a.startswith("rsa-"))]
    return own + [a for a in ALGORITHMS if a not in own]


def reason_for(exc: Exception) -> CheckReason:
    """Why the SSH server did not let DCS in."""
    match exc:
        case asyncssh.HostKeyNotVerifiable():
            return "ssh_host_key_changed"
        case asyncssh.PermissionDenied():
            return "ssh_refused"
        case asyncssh.ChannelOpenError(code=asyncssh.OPEN_CONNECT_FAILED):
            return "ssh_database_unreachable"
        case asyncssh.ChannelOpenError():
            return "ssh_forward_refused"
    return "ssh_unreachable"  # no answer, not an SSH server, or one too old to agree on a safe algorithm


FAILURES: Final = (asyncssh.Error, OSError)  # a timeout is an OSError


@dataclass
class Tunnel:
    """This end of a tunnel: ``port`` here leads to ``host``:``to_port`` as the SSH server knows them."""

    ssh: asyncssh.SSHClientConnection
    host: str
    to_port: int
    port: int = 0
    # Why the server opened no way to the database. Until it opens one or says why not, it is still trying to reach it:
    # a driver that gives up first gave up on that.
    refusal: CheckReason | None = "ssh_database_unreachable"
    carrying: set[asyncio.Task[Any]] = field(default_factory=set)

    def failure(self) -> CheckReason | None:
        """Why a driver's connection came to nothing, if it is this tunnel's doing and not the database's."""
        return "ssh_unreachable" if self.ssh.is_closed() else self.refusal

    async def carry(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """One connection of the driver's, carried until either side ends it."""
        task = asyncio.current_task()
        assert task is not None  # noqa: S101 - asyncio runs a server's callback in a task of its own
        self.carrying.add(task)
        try:
            there, back = await self.ssh.open_connection(self.host, self.to_port, encoding=None)
            self.refusal = None
            try:
                async with asyncio.TaskGroup() as both:
                    both.create_task(_pour(reader, back))
                    both.create_task(_pour(there, writer))
            except* FAILURES:
                pass  # the driver sees its connection end, and says so itself
            finally:
                back.close()
        except FAILURES as exc:
            self.refusal = reason_for(exc)
        finally:
            writer.close()
            self.carrying.discard(task)


async def _pour(reader: Any, writer: Any) -> None:
    while chunk := await reader.read(CHUNK):
        writer.write(chunk)
        await writer.drain()
    if writer.can_write_eof():
        writer.write_eof()


@contextlib.asynccontextmanager
async def tunnel(
    ssh: SourceSsh, address: str, key: str, to: tuple[str, int], timeout_s: float
) -> AsyncIterator[Tunnel]:
    """A tunnel through ``ssh``'s server at the checked ``address`` to ``to``, for as long as the block runs."""
    if ssh.host_key is None:
        raise ConnectorError("ssh_host_key_unconfirmed")
    try:
        confirmed, ours = asyncssh.import_public_key(ssh.host_key), asyncssh.import_private_key(key)
    except asyncssh.KeyImportError:
        raise ConnectorError("invalid_settings") from None
    try:
        connection = await asyncssh.connect(
            address,
            ssh.port,
            config=None,
            username=ssh.user,
            known_hosts=([confirmed], [], []),
            server_host_key_algs=algorithms(confirmed),
            x509_trusted_certs=None,
            client_keys=[ours],
            agent_path=None,
            gss_host=None,
            preferred_auth="publickey",
            compression_algs=None,
            connect_timeout=timeout_s,
            login_timeout=timeout_s,
            keepalive_interval=KEEPALIVE_S,
            keepalive_count_max=KEEPALIVES,
        )
    except FAILURES as exc:
        raise ConnectorError(reason_for(exc)) from None
    async with connection:
        this = Tunnel(connection, *to)
        server = await asyncio.start_server(this.carry, HERE, 0)
        this.port = server.sockets[0].getsockname()[1]
        try:
            yield this
        finally:
            server.close()
            for task in this.carrying:
                task.cancel()


def _checked(ssh: SourceSsh, private_hosts: Sequence[str], resolver: Resolver) -> str:
    """The address DCS connects to the SSH server at: a checked one, as for a database reached directly."""
    name = ssh.host.rstrip(".").lower()
    private = frozenset(h.rstrip(".").lower() for h in private_hosts) & {name}
    try:
        return EgressPolicy(frozenset({name}), private, resolver).addresses(name, ssh.port, "https")[0]
    except OSError:
        raise ConnectorError("ssh_unreachable") from None


async def shown_host_key(
    ssh: SourceSsh, timeout_s: float, private_hosts: Sequence[str] = (), resolver: Resolver = resolve
) -> str:
    """The key the source's SSH server shows now, as one OpenSSH line: nothing is signed in to, and nothing is trusted
    by looking."""
    try:
        async with asyncio.timeout(timeout_s):
            address = await asyncio.to_thread(_checked, ssh, private_hosts, resolver)
            shown = await asyncssh.get_server_host_key(
                address, ssh.port, config=None, server_host_key_algs=list(ALGORITHMS)
            )
    except FAILURES as exc:
        raise ConnectorError(reason_for(exc)) from None
    if shown is None:  # a key exchange without a host key: not one DCS asks for
        raise ConnectorError("ssh_unreachable")
    return shown.export_public_key().decode("ascii").strip()


def tunnel_reach(
    spec: ConnectorSpec,
    ssh: SourceSsh,
    key: str,
    *,
    timeout_s: float,
    private_hosts: Sequence[str] = (),
    resolver: Resolver = resolve,
    tls: SourceTls | None = None,
    usual_port: int | None = None,
) -> Reach:
    """How a database connector reaches its server through its owner's SSH server (``egress.database_reach`` is the
    direct way). Inside the tunnel TLS is the engine's own choice, unverified, unless the owner chose what to trust the
    database by: the way there is encrypted, and what is beyond the SSH server is the owner's network (P5-Q8)."""

    @contextlib.contextmanager
    def reach(cfg: ResolvedConfig) -> Iterator[Target]:
        names = spec.get("hosts", [])
        host, typed = cfg.settings.get(names[0]) if names else None, cfg.settings.get("port")
        port = usual_port if typed is None else typed
        if not isinstance(host, str) or not host or not isinstance(port, int):
            raise ConnectorError("invalid_settings")
        address = _checked(ssh, private_hosts, resolver)
        with (
            trusting(tls, plain=True) as trusted,
            start_blocking_portal(name="ssh-tunnel") as portal,
            portal.wrap_async_context_manager(tunnel(ssh, address, key, (host, port), timeout_s)) as this,
        ):
            try:
                yield Target(host, HERE, this.port, trusted)
            except Exception:
                if (reason := this.failure()) is None:
                    raise
                # The driver saw a connection end; the tunnel knows why
                raise ConnectorError(reason) from None

    return reach

"""The egress guard (P4-T4b, ADR-0117, SPEC §8.8): where a sync may connect.

A connector names its vendor's hosts (``BASE_URL`` and ``HOSTS``); an address the owner types (a self-hosted shop) is
a setting the connector's spec lists under ``hosts``. Every connection a sync opens, each redirect's included, is
checked when it is made:

* its host must be one the sync allows: the connector's, or a host the owner typed;
* the name is resolved once, and every address it resolves to must be public: never private, loopback, link-local
  (the cloud metadata address among them), shared (CGNAT), multicast, reserved or unspecified, as IPv4, as IPv6, or
  as IPv4 inside IPv6 (mapped, NAT64, 6to4; Teredo is refused);
* the socket connects to an address that was checked, so a second DNS answer cannot move it (no rebinding window),
  while TLS still checks the certificate against the host's name;
* https only; http, and private addresses, only for a host the deployment names (``acquire_private_hosts``: the
  vendor simulator in dev and CI; staging and production allow none).

A refusal is ``ConnectorError("blocked_address")`` raised before a byte is sent, which nothing retries. Proxies from
the environment are ignored and a proxy is refused, so nothing routes around the check.

A database (``database_reach``, P5-T2a, ADR-0154) goes through the same check: the host the owner typed, resolved
once, every address public, and the driver told to connect to a checked address while it verifies TLS for the name.
No TLS only for a host the deployment names, as for http. What the driver trusts is the public CAs, or the CA or the one
certificate the owner chose (P5-T2c, ADR-0166). One behind an SSH server of its owner's is reached through that
(``tunnel``, P5-T2b, ADR-0175), which goes through the same check.

A source may name no port where its engine has a usual one. An engine whose clusters are known by a DNS service record
(MongoDB's ``_mongodb._tcp``, ADR-0172) is then asked for at what the record says: each member must be under the
owner's host's own domain, so that whoever answers for the record cannot send DCS elsewhere, and goes through the check
above; the first that takes a connection is read.
"""

from __future__ import annotations

import contextlib
import hashlib
import ipaddress
import socket
import ssl
import tempfile
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass
from typing import Any, ClassVar
from urllib.parse import urlsplit

import dns.exception
import dns.resolver
import requests
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool
from urllib3.exceptions import ConnectTimeoutError, NameResolutionError

from acquire_worker.sources import SourceTls
from dcs_connector_sdk.rest import ConnectorError, RestConnector, default_session
from dcs_connector_sdk.sql.base import Reach, Target, Tls
from dcs_connector_sdk.sql.warehouse import Warehouse
from dcs_connector_sdk.types import ResolvedConfig
from dcs_contracts.connector_spec import ConnectorSpec

Address = ipaddress.IPv4Address | ipaddress.IPv6Address
Resolver = Callable[[str, int], Sequence[tuple[Any, ...]]]
Services = Callable[[str], Sequence[tuple[str, int]]]
MAX_REDIRECTS = 5
MAX_MEMBERS = 12  # of a cluster, tried in the record's order
DNS_S = 10
DIAL_S = 5
NAT64 = ipaddress.IPv6Network("64:ff9b::/96")
NAT64_LOCAL = ipaddress.IPv6Network("64:ff9b:1::/48")


def resolve(host: str, port: int) -> Sequence[tuple[Any, ...]]:
    return socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)


def services(name: str) -> Sequence[tuple[str, int]]:
    """What a DNS service record says of ``name``, as (host, port), the preferred first; none when there is no such
    record. ``OSError`` when no name server answers."""
    try:
        found = dns.resolver.resolve(name, "SRV", lifetime=DNS_S, search=False)
    except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer):
        return []
    except dns.exception.DNSException as exc:
        raise OSError(type(exc).__name__) from None
    ranked = sorted(found, key=lambda r: (r.priority, -r.weight, r.target.to_text()))
    return [(r.target.to_text(omit_final_dot=True).lower(), int(r.port)) for r in ranked]


def dials(address: str, port: int) -> bool:
    try:
        socket.create_connection((address, port), timeout=DIAL_S).close()
    except OSError:
        return False
    return True


def is_public(address: Address) -> bool:
    """Whether a sync may connect to ``address``: a public unicast address, IPv4 inside IPv6 judged as IPv4."""
    if isinstance(address, ipaddress.IPv6Address):
        if address.teredo is not None or address in NAT64_LOCAL:
            return False
        if address.ipv4_mapped is not None:
            return is_public(address.ipv4_mapped)
        if address in NAT64:
            return is_public(ipaddress.IPv4Address(int(address) & 0xFFFFFFFF))
        if address.sixtofour is not None:
            return is_public(address.sixtofour)
    return address.is_global and not address.is_multicast


def host_of(url: str) -> str:
    """The host of an http(s) URL, as the guard compares it (lower case, no trailing dot)."""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ConnectorError("invalid_settings")
    return parts.hostname.rstrip(".").lower()


@dataclass(frozen=True)
class EgressPolicy:
    hosts: frozenset[str]  # the host names this sync may reach
    private_ok: frozenset[str] = frozenset()  # of those, the ones allowed at private addresses and over http
    resolver: Resolver = resolve
    # domains any of whose subdomains it may reach (a connector's ``*.<domain>`` HOSTS: a drive's per-tenant download
    # hosts, ADR-0147); public addresses and https only, never private
    domains: frozenset[str] = frozenset()

    def allows(self, name: str) -> bool:
        return name in self.hosts or any(name.endswith("." + d) for d in self.domains)

    def addresses(self, host: str, port: int, scheme: str) -> list[str]:
        """The checked addresses to connect to, in the resolver's order. ``ConnectorError`` when the host or any of
        its addresses is refused; ``OSError`` when the name does not resolve."""
        name = host.rstrip(".").lower()
        if not self.allows(name):
            raise ConnectorError("blocked_address")
        private = name in self.private_ok
        if scheme != "https" and not private:
            raise ConnectorError("blocked_address")
        found: list[str] = []
        for info in self.resolver(name, port):
            text = str(info[4][0]).split("%", 1)[0]  # an IPv6 scope ID is not part of the address
            if text not in found:
                found.append(text)
        if not found:
            raise OSError("the name resolved to no address")
        if not private and not all(is_public(ipaddress.ip_address(a)) for a in found):
            raise ConnectorError("blocked_address")  # one private answer is enough to refuse the name
        return found


def policy_for(
    connector: type[RestConnector] | type[Warehouse],
    spec: ConnectorSpec,
    cfg: ResolvedConfig,
    private_hosts: Iterable[str] = (),
    resolver: Resolver = resolve,
) -> EgressPolicy:
    """The hosts one sync may reach: the connector's own, its base URL for this source (the simulator's, the
    account's address its sign-in answered or its setting names, ADR-0130), the hosts the owner typed."""
    listed = [h.rstrip(".").lower() for h in connector.HOSTS]
    hosts = {host_of(connector.BASE_URL), *(h for h in listed if not h.startswith("*."))}
    domains = frozenset(h[2:] for h in listed if h.startswith("*.") and h.count(".") >= 2)
    with contextlib.suppress(ConnectorError):  # an address that does not fit: the connector refuses it first
        hosts.add(host_of(connector.base_for(spec, cfg)))
    for name in spec.get("hosts", []):
        typed = cfg.settings.get(name)
        if typed:
            hosts.add(host_of(str(typed)))
    private = {h.rstrip(".").lower() for h in private_hosts}
    return EgressPolicy(frozenset(hosts), frozenset(private & hosts), resolver, domains)


@contextlib.contextmanager
def trusting(tls: SourceTls | None, plain: bool) -> Iterator[Tls]:
    """The source's TLS as its driver takes it: the owner's certificate in a file while the connection is made.
    ``plain``: a host this deployment names as its own (dev and CI) or one inside an SSH tunnel, the only ones ever
    reached without TLS."""
    if tls is None:
        yield Tls("none") if plain else Tls()
        return
    pin = None
    if tls.mode == "pinned":
        pin = hashlib.sha256(ssl.PEM_cert_to_DER_cert(tls.certificate)).hexdigest()
    with tempfile.NamedTemporaryFile("w", suffix=".pem", encoding="ascii", delete_on_close=False) as file:
        file.write(tls.certificate)
        file.close()
        yield Tls("verify", file.name, pin, tls.check_name)


def database_reach(
    spec: ConnectorSpec,
    private_hosts: Iterable[str] = (),
    resolver: Resolver = resolve,
    tls: SourceTls | None = None,
    *,
    usual_port: int | None = None,
    service: str | None = None,
    records: Services = services,
    dial: Callable[[str, int], bool] = dials,
) -> Reach:
    """How a database connector reaches its server: directly, at an address the guard checked, over TLS that trusts the
    public CAs or what the owner chose (``tls``, ADR-0166). ``usual_port`` and ``service`` are the connector's
    (``TableConnector.DEFAULT_PORT``, ``SERVICE``), for a source that names no port."""
    private = frozenset(h.rstrip(".").lower() for h in private_hosts)

    def checked(name: str, port: int) -> str:
        # The first, as the resolver orders them (RFC 6724: one this machine can reach comes first)
        return EgressPolicy(frozenset({name}), private & {name}, resolver).addresses(name, port, "https")[0]

    def member(name: str) -> tuple[str, str, int] | None:
        """The member of the cluster ``name`` to read, as (host, address, port); None: ``name`` is no cluster's."""
        members = [] if service is None else records(f"{service}.{name}")[:MAX_MEMBERS]
        domain = name.partition(".")[2]
        if members and ("." not in domain or any(not h.endswith("." + domain) for h, _ in members)):
            raise ConnectorError("blocked_address")
        places: list[tuple[str, str, int]] = []
        for host, port in members:
            with contextlib.suppress(OSError):  # a member whose name is gone: another may stand
                places.append((host, checked(host, port), port))
        if members and not places:
            raise OSError("no member's name resolved")
        return next((p for p in places if dial(p[1], p[2])), places[0] if places else None)

    @contextlib.contextmanager
    def reach(cfg: ResolvedConfig) -> Iterator[Target]:
        names = spec.get("hosts", [])
        host, typed = cfg.settings.get(names[0]) if names else None, cfg.settings.get("port")
        port = usual_port if typed is None else typed
        if not isinstance(host, str) or not host or not isinstance(port, int):
            raise ConnectorError("invalid_settings")
        name = host.rstrip(".").lower()
        try:
            found = member(name) if typed is None else None
            place = found or (host, checked(name, port), port)
        except OSError:
            raise ConnectorError("unreachable") from None
        with trusting(tls, name in private) as trusted:
            yield Target(*place, trusted)

    return reach


class _Guarded:
    """Mixed into urllib3's connections: ``_new_conn`` connects only to an address the policy checked."""

    policy: ClassVar[EgressPolicy]
    guard_scheme: ClassVar[str]
    host: str
    port: int
    _dns_host: str

    def _new_conn(self) -> socket.socket:
        try:
            checked = self.policy.addresses(self.host, self.port, self.guard_scheme)
        except OSError as exc:
            raise NameResolutionError(self.host, self, socket.gaierror(str(exc))) from exc  # type: ignore[arg-type]
        failure: Exception = OSError("no address")
        for address in checked:
            self._dns_host = address  # the socket's address; the Host header and TLS keep the name
            try:
                sock: socket.socket = super()._new_conn()  # type: ignore[misc]
            except ConnectTimeoutError as exc:  # NewConnectionError too: try the next checked address
                failure = exc
            else:
                return sock
        raise failure


def _pools(policy: EgressPolicy) -> dict[str, type[HTTPConnectionPool]]:
    """Pool classes whose connections carry ``policy`` (a class attribute: urllib3 builds them itself)."""

    class Http(_Guarded, HTTPConnection):
        guard_scheme = "http"

    class Https(_Guarded, HTTPSConnection):
        guard_scheme = "https"

    Http.policy = Https.policy = policy

    class HttpPool(HTTPConnectionPool):
        ConnectionCls = Http

    class HttpsPool(HTTPSConnectionPool):
        ConnectionCls = Https

    return {"http": HttpPool, "https": HttpsPool}


class GuardedAdapter(HTTPAdapter):
    """requests' adapter with the guard in every connection it opens; proxies are refused."""

    def __init__(self, policy: EgressPolicy) -> None:
        self.policy = policy
        super().__init__(max_retries=0)  # dlt's session retries; the adapter never does

    def init_poolmanager(self, *args: Any, **kwargs: Any) -> None:
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = _pools(self.policy)

    def proxy_manager_for(self, proxy: str, **proxy_kwargs: Any) -> Any:
        raise ConnectorError("blocked_address")


def guarded_session(policy: EgressPolicy, **retries: Any) -> requests.Session:
    """The SDK's retrying session (``default_session``'s arguments), every connection through the guard; the
    activities put the source's rate limit on it (``ratelimit.limit``, ADR-0126)."""
    session = default_session(**retries)
    adapter = GuardedAdapter(policy)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    session.trust_env = False  # no proxy or .netrc from the environment
    session.max_redirects = MAX_REDIRECTS
    return session

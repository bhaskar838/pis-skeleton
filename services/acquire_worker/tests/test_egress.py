"""The egress guard (ADR-0117, SPEC §8.8): a sync connects only to the hosts it may reach, at public addresses it
checked itself, redirects included; a local server stands in for a vendor the deployment allows at a private
address (the simulator's case)."""

from __future__ import annotations

import ipaddress
import socket
import threading
from collections.abc import Iterator, Mapping, Sequence
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, ClassVar, cast

import dns.exception
import dns.name
import dns.resolver
import pytest
import requests

from acquire_worker.activities import vendor_base_url
from acquire_worker.connectors import ConnectorRegistry
from acquire_worker.egress import (
    EgressPolicy,
    GuardedAdapter,
    database_reach,
    dials,
    guarded_session,
    host_of,
    is_public,
    policy_for,
    services,
)
from acquire_worker.oauth import OAuthActivities
from acquire_worker.sources import SourceTls
from control_api.certificates_testing import authority, issue
from control_api.settings import ControlSettings
from dcs_connector_bigquery import BigQuery
from dcs_connector_sdk import simulator
from dcs_connector_sdk.oauth import load_providers
from dcs_connector_sdk.rest import ConnectorError, RestConnector, RestStream
from dcs_connector_sdk.sql.connector import Target, Tls
from dcs_connector_sdk.sql.testing import Lite
from dcs_connector_sdk.types import ResolvedConfig, StreamSelection

PUBLIC = [
    "8.8.8.8",
    "93.184.216.34",
    "2606:4700:4700::1111",
    "::ffff:8.8.8.8",  # IPv4-mapped: judged as its IPv4
    "64:ff9b::808:808",  # NAT64 of 8.8.8.8
    "2002:808:808::1",  # 6to4 of 8.8.8.8
]
REFUSED = [
    "10.0.0.1",
    "172.16.5.4",
    "192.168.1.1",
    "127.0.0.1",
    "169.254.169.254",  # the cloud metadata address
    "100.64.0.1",  # shared address space (CGNAT)
    "0.0.0.0",  # noqa: S104 - a test value
    "224.0.0.1",
    "239.255.255.250",
    "240.0.0.1",
    "255.255.255.255",
    "198.18.0.1",
    "::",
    "::1",
    "fe80::1",
    "fc00::1",
    "fd00:ec2::254",  # the metadata address over IPv6
    "ff02::1",
    "::ffff:127.0.0.1",
    "::ffff:169.254.169.254",
    "64:ff9b::a00:1",  # NAT64 of 10.0.0.1
    "64:ff9b:1::a00:1",  # local-use NAT64
    "2002:a00:1::1",  # 6to4 of 10.0.0.1
    "2001:0:4136:e378:8000:63bf:3fff:fdd2",  # Teredo
]


@pytest.mark.parametrize("address", PUBLIC)
def test_public_addresses_may_be_reached(address: str) -> None:
    assert is_public(ipaddress.ip_address(address))


@pytest.mark.parametrize("address", REFUSED)
def test_private_and_special_addresses_never_are(address: str) -> None:
    assert not is_public(ipaddress.ip_address(address))


def answers(table: Mapping[str, Sequence[str]]) -> Any:
    """A resolver answering from ``table`` (getaddrinfo's shape); an unknown name does not resolve."""

    def resolver(host: str, port: int) -> list[tuple[Any, ...]]:
        if host not in table:
            raise socket.gaierror(socket.EAI_NONAME, "unknown name")
        out = []
        for a in table[host]:
            family = socket.AF_INET6 if ":" in a else socket.AF_INET
            out.append((family, socket.SOCK_STREAM, 6, "", (a, port)))
        return out

    return resolver


def test_a_host_must_be_allowed_and_every_answer_public() -> None:
    policy = EgressPolicy(
        frozenset({"api.vendor.test", "mixed.test", "sim.test", "scoped.test", "nothing.test"}),
        frozenset({"sim.test"}),
        answers(
            {
                "api.vendor.test": ["93.184.216.34", "93.184.216.34", "2606:4700:4700::1111"],
                "mixed.test": ["93.184.216.34", "10.0.0.7"],
                "sim.test": ["172.18.0.5"],
                "scoped.test": ["2606:4700:4700::1111%eth0"],
                "nothing.test": [],
            }
        ),
    )
    assert policy.addresses("API.Vendor.test.", 443, "https") == ["93.184.216.34", "2606:4700:4700::1111"]
    assert policy.addresses("scoped.test", 443, "https") == ["2606:4700:4700::1111"]
    assert policy.addresses("sim.test", 8080, "http") == ["172.18.0.5"]  # the deployment's own host
    for host, scheme in (
        ("other.test", "https"),  # not one of the sync's hosts
        ("api.vendor.test", "http"),  # https only
        ("mixed.test", "https"),  # one private answer is enough
    ):
        with pytest.raises(ConnectorError) as refused:
            policy.addresses(host, 443, scheme)
        assert refused.value.reason == "blocked_address"
    with pytest.raises(OSError, match="no address"):
        policy.addresses("nothing.test", 443, "https")


class Shop(RestConnector):
    id = "shop"
    version = "1.0.0"
    BASE_URL = "https://API.Shop.test/v1"
    HOSTS = ("files.shop.test.",)
    CHECK = ("/me", {})
    SPEC_DOC: ClassVar[dict[str, Any]] = {
        "connector_spec_version": "1.0",
        "connector": "shop",
        "version": "1.0.0",
        "auth": [{"type": "api_key", "fields": [{"name": "api_key", "title": "API key", "secret": True}]}],
        "config_schema": {
            "type": "object",
            "properties": {"store_url": {"type": "string", "title": "Store", "format": "uri"}},
            "additionalProperties": False,
        },
        "hosts": ["store_url"],
        "streams": [
            {
                "name": "orders",
                "title": "Orders",
                "primary_key": ["id"],
                "cursor_field": None,
                "default": True,
            }
        ],
        "rate_limit": {"strategy": "fixed", "default_rps": 5, "scope": "credential"},
    }
    STREAMS: ClassVar[Mapping[str, RestStream]] = {"orders": RestStream("/orders", None, "single_page")}

    def auth(self, cfg: ResolvedConfig) -> requests.auth.AuthBase | None:
        return None


def cfg(**settings: Any) -> ResolvedConfig:
    return ResolvedConfig(settings=settings, auth_type="api_key", credentials={"api_key": "egress-test"})


def test_a_sync_reaches_its_connectors_hosts_its_base_url_and_the_hosts_the_owner_typed() -> None:
    spec = Shop().spec()
    plain = policy_for(Shop, spec, cfg())
    assert plain.hosts == {"api.shop.test", "files.shop.test"} and plain.private_ok == frozenset()
    typed = policy_for(
        Shop,
        spec,
        ResolvedConfig(
            {"store_url": "https://Mine.example/shop"}, "api_key", {}, base_url="http://sim.test:8080"
        ),
        private_hosts=["sim.test.", "elsewhere.test"],
    )
    assert typed.hosts == {"api.shop.test", "files.shop.test", "mine.example", "sim.test"}
    assert typed.private_ok == {"sim.test"}  # only a host this sync reaches anyway
    with pytest.raises(ConnectorError) as bad:
        policy_for(Shop, spec, cfg(store_url="ftp://mine.example/"))
    assert bad.value.reason == "invalid_settings"
    assert host_of("https://[2606:4700::1]:8443/x") == "2606:4700::1"


def test_a_warehouse_is_reached_at_its_vendors_hosts_alone() -> None:
    config = ResolvedConfig({"project": "acme-analytics"}, "oauth2", {"access_token": "t"})
    policy = policy_for(BigQuery, BigQuery(requests.Session()).spec(), config, ["db.internal"])
    assert policy.hosts == {"bigquery.googleapis.com", "oauth2.googleapis.com"}
    assert policy.private_ok == policy.domains == frozenset()


def test_no_private_vendor_host_in_staging_or_production() -> None:
    with pytest.raises(ValueError, match="acquire_private_hosts"):
        ControlSettings(env="prod", object_lock_mode="compliance", acquire_private_hosts=["sim.test"])
    assert ControlSettings(env="ci", acquire_private_hosts=["sim.test"]).acquire_private_hosts == ["sim.test"]


@pytest.mark.parametrize("field", ["vendor_simulator_url", "vendor_simulator_public_url"])
def test_no_vendor_simulator_in_staging_or_production(field: str) -> None:
    with pytest.raises(ValueError, match="vendor_simulator_url"):
        ControlSettings(env="staging", object_lock_mode="compliance", **{field: "http://vendor-sim:8090"})


async def test_the_simulator_stands_in_for_every_vendor_when_the_deployment_names_it() -> None:
    """The connector's address, the provider's token endpoint and the app (P4-T5b2, ADR-0122 §8); without a simulator
    the vendor's own, and the panel's app."""
    on = ControlSettings(env="ci", vendor_simulator_url="http://vendor-sim:8090/")
    off = ControlSettings(env="ci")
    nothing = cast(Any, None)

    shipped = ConnectorRegistry({"shop": Shop}, {"bigquery": BigQuery, "lite": Lite})
    shop, bigquery, lite = shipped.get("shop"), shipped.database("bigquery"), shipped.database("lite")
    assert shop is not None and bigquery is not None and lite is not None
    assert vendor_base_url(on, shop) == "http://vendor-sim:8090/api/shop/v1"
    assert vendor_base_url(on, bigquery) == "http://vendor-sim:8090/api/bigquery/bigquery/v2"
    assert vendor_base_url(on, lite) is None  # its own driver connects to it
    assert vendor_base_url(off, shop) is None and vendor_base_url(off, bigquery) is None
    hubspot = load_providers()["hubspot"]

    def oauth(settings: ControlSettings) -> OAuthActivities:
        return OAuthActivities(settings, nothing, nothing, nothing, nothing, None, {"hubspot": hubspot})

    at_sim = oauth(on).provider("hubspot")
    assert at_sim is not None and at_sim.token_url == "http://vendor-sim:8090/oauth/hubspot/token"
    assert oauth(off).provider("hubspot") == hubspot and oauth(on).provider("other") is None
    assert await oauth(on).app(hubspot) == (simulator.CLIENT_ID, simulator.CLIENT_SECRET)


# ---------------------------------------------------------------------------------------------- over the wire
class _Vendor(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        if self.path.startswith("/redirect"):
            self.send_response(302)
            self.send_header("Location", self.path.split("to=", 1)[1])
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = b'{"ok": true, "host": "%s"}' % self.headers["Host"].encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: Any) -> None:
        pass


@pytest.fixture
def vendor() -> Iterator[int]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Vendor)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server.server_address[1]
    server.shutdown()
    server.server_close()


def guarded(*, resolve: Mapping[str, Sequence[str]], hosts: set[str], private: set[str]) -> requests.Session:
    policy = EgressPolicy(frozenset(hosts), frozenset(private), answers(resolve))
    return guarded_session(policy, max_attempts=1, backoff=0, max_delay_s=0)


def test_a_connection_goes_to_the_address_the_guard_checked(vendor: int) -> None:
    """``sim.test`` exists only in the guard's resolver: the request arrives, so urllib3 never asked DNS again."""
    session = guarded(resolve={"sim.test": ["127.0.0.1"]}, hosts={"sim.test"}, private={"sim.test"})
    answer = session.get(f"http://sim.test:{vendor}/ok", timeout=5)
    assert answer.status_code == 200 and answer.json() == {"ok": True, "host": f"sim.test:{vendor}"}


def test_the_next_checked_address_is_tried_when_one_refuses(vendor: int) -> None:
    session = guarded(
        resolve={"sim.test": ["127.0.0.3", "127.0.0.1"]}, hosts={"sim.test"}, private={"sim.test"}
    )
    assert session.get(f"http://sim.test:{vendor}/ok", timeout=5).status_code == 200


def test_a_connection_nobody_answers_fails_as_unreachable(vendor: int) -> None:
    session = guarded(resolve={"sim.test": ["127.0.0.3"]}, hosts={"sim.test"}, private={"sim.test"})
    with pytest.raises(requests.ConnectionError):
        session.get(f"http://sim.test:{vendor}/ok", timeout=5)


@pytest.mark.parametrize(
    "target",
    [
        "http://169.254.169.254/latest/meta-data/",  # the metadata address, not a host of the sync
        "http://inside.test:{port}/ok",  # a host of the sync that resolves to a private address
        "https://vendor.test/ok",  # allowed and public, but the redirect is followed only where it may go
    ],
)
def test_each_redirect_is_checked_again(vendor: int, target: str) -> None:
    session = guarded(
        resolve={"sim.test": ["127.0.0.1"], "inside.test": ["10.1.2.3"], "vendor.test": ["10.9.9.9"]},
        hosts={"sim.test", "inside.test", "vendor.test"},
        private={"sim.test"},
    )
    with pytest.raises(ConnectorError) as refused:
        session.get(f"http://sim.test:{vendor}/redirect?to={target.format(port=vendor)}", timeout=5)
    assert refused.value.reason == "blocked_address"


def test_a_name_that_does_not_resolve_is_unreachable_and_a_private_answer_blocked() -> None:
    session = guarded(resolve={"shop.test": ["10.0.0.5"]}, hosts={"shop.test", "gone.test"}, private=set())
    with pytest.raises(requests.ConnectionError):
        session.get("https://gone.test/x", timeout=5)
    with pytest.raises(ConnectorError) as refused:
        session.get("https://shop.test/x", timeout=5)
    assert refused.value.reason == "blocked_address"


def test_proxies_are_refused_and_the_environment_ignored(
    monkeypatch: pytest.MonkeyPatch, vendor: int
) -> None:
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")  # would break the request if it were read
    session = guarded(resolve={"sim.test": ["127.0.0.1"]}, hosts={"sim.test"}, private={"sim.test"})
    assert session.get(f"http://sim.test:{vendor}/ok", timeout=5).status_code == 200
    with pytest.raises(ConnectorError):
        session.get(f"http://sim.test:{vendor}/ok", proxies={"http": "http://proxy.test:3128"}, timeout=5)
    assert isinstance(session.get_adapter("https://x.test"), GuardedAdapter)


def test_a_connectors_check_and_read_say_blocked_address() -> None:
    """The SDK hears the guard as a reason code, never retried, never the vendor's words."""
    session = guarded(resolve={"api.shop.test": ["192.168.0.10"]}, hosts={"api.shop.test"}, private=set())
    shop = Shop(session)
    check = shop.check(cfg())
    assert (check.ok, check.reason) == (False, "blocked_address")
    with pytest.raises(ConnectorError) as refused:
        list(shop.read(cfg(), [StreamSelection("orders")], {}))
    assert (refused.value.reason, refused.value.stream) == ("blocked_address", "orders")


class OwnAddress(Shop):
    """A connector whose API address is the account's, kept from its sign-in (ADR-0130)."""

    id = "own"
    BASE_FROM = "instance_url"
    SPEC_DOC: ClassVar[dict[str, Any]] = Shop.SPEC_DOC | {
        "connector": "own",
        "auth": [{"type": "oauth2", "provider": "salesforce"}],
    }


@pytest.mark.parametrize(
    ("instance_url", "reached"),
    [
        ("https://Northwind.my.salesforce.com", "northwind.my.salesforce.com"),
        ("https://evil.test", None),  # does not fit the provider's pattern: never allowed
        (None, None),
    ],
)
def test_a_sync_reaches_the_address_its_sign_in_answered_when_it_fits(
    instance_url: str | None, reached: str | None
) -> None:
    credentials = {"access_token": "at"} | ({"instance_url": instance_url} if instance_url else {})
    policy = policy_for(OwnAddress, OwnAddress().spec(), ResolvedConfig({}, "oauth2", credentials))
    assert policy.hosts == {"api.shop.test", "files.shop.test", *([reached] if reached else [])}


# ------------------------------------------------------------------------------------------- databases (ADR-0154)
DATABASE: Any = {"hosts": ["host"]}  # what the guard reads of a spec


def database(**settings: Any) -> ResolvedConfig:
    return ResolvedConfig({"host": "db.client.test", "port": 5432, **settings}, "basic", {})


def test_a_database_is_reached_at_a_checked_address_under_its_own_name() -> None:
    resolver = answers({"db.client.test": ["93.184.216.34", "2606:4700:4700::1111"], "pg": ["172.18.0.9"]})
    with database_reach(DATABASE, (), resolver)(database(host="DB.client.test")) as target:
        assert target == Target("DB.client.test", "93.184.216.34", 5432, Tls("verify"))
    with database_reach(DATABASE, ("pg",), resolver)(database(host="pg")) as target:
        assert target == Target("pg", "172.18.0.9", 5432, Tls("none"))  # one the deployment names: dev and CI


def test_a_database_is_trusted_by_what_its_owner_chose() -> None:
    """ADR-0166: the certificate waits in a file while the connection is made, and is gone after it."""
    ca, server = authority(), issue("stone-01")
    resolver = answers({"db.client.test": ["93.184.216.34"], "pg": ["172.18.0.9"]})
    with database_reach(DATABASE, (), resolver, SourceTls("ca", ca.pem))(database()) as target:
        kept = Path(str(target.tls.ca_file))
        assert target.tls == Tls("verify", str(kept)) and kept.read_text("ascii") == ca.pem
    assert not kept.exists()
    with database_reach(DATABASE, (), resolver, SourceTls("ca", ca.pem, check_name=False))(
        database()
    ) as target:
        assert not target.tls.check_name and target.tls.pinned_sha256 is None
    pinned = SourceTls("pinned", server.pem, check_name=False)
    for host in ("db.client.test", "pg"):  # a deployment's own host keeps to its owner's choice too
        with database_reach(DATABASE, ("pg",), resolver, pinned)(database(host=host)) as target:
            assert (target.tls.mode, target.tls.pinned_sha256) == ("verify", server.sha256)
            assert not target.tls.check_name


@pytest.mark.parametrize("address", REFUSED)
def test_a_database_at_a_private_address_is_never_reached(address: str) -> None:
    resolver = answers({"db.client.test": ["93.184.216.34", address]})
    with (
        pytest.raises(ConnectorError) as refused,
        database_reach(DATABASE, ("pg",), resolver)(database()),
    ):
        pass
    assert refused.value.reason == "blocked_address"


@pytest.mark.parametrize(
    ("spec", "settings", "reason"),
    [
        (DATABASE, {"host": "nowhere.test"}, "unreachable"),
        (DATABASE, {"host": ""}, "invalid_settings"),
        (DATABASE, {"host": 7}, "invalid_settings"),
        (DATABASE, {"port": "5432"}, "invalid_settings"),
        ({}, {}, "invalid_settings"),
    ],
)
def test_a_database_that_cannot_be_reached_says_why(spec: Any, settings: dict[str, Any], reason: str) -> None:
    with (
        pytest.raises(ConnectorError) as refused,
        database_reach(spec, (), answers({}))(database(**settings)),
    ):
        pass
    assert refused.value.reason == reason


# ------------------------------------------------------------------- a cluster known by a service record (ADR-0172)
CLUSTER = {
    "s0.abcde.mongo.test": ["93.184.216.34"],
    "s1.abcde.mongo.test": ["93.184.216.35"],
    "inside.abcde.mongo.test": ["10.0.0.7"],
    "cluster0.abcde.mongo.test": ["93.184.216.40"],
    "mongo.test": ["93.184.216.41"],
}


def cluster(
    members: list[tuple[str, int]], up: Sequence[str] = ("93.184.216.34",), **settings: Any
) -> tuple[Target | str, list[str]]:
    """Where the guard leads a source whose service record names ``members``, or why it does not, and the records it
    asked for."""
    asked: list[str] = []

    def records(name: str) -> Sequence[tuple[str, int]]:
        asked.append(name)
        return members

    reach = database_reach(
        DATABASE, (), answers(CLUSTER), usual_port=27017, service="_mongodb._tcp", records=records,
        dial=lambda address, _: address in up,
    )  # fmt: skip
    cfg = ResolvedConfig({"host": "Cluster0.abcde.mongo.test", **settings}, "basic", {})
    try:
        with reach(cfg) as target:
            return target, asked
    except ConnectorError as exc:
        return exc.reason, asked


def test_a_cluster_is_read_at_the_first_member_that_answers() -> None:
    both = [("s0.abcde.mongo.test", 27017), ("s1.abcde.mongo.test", 27018)]
    record = ["_mongodb._tcp.cluster0.abcde.mongo.test"]
    first = Target("s0.abcde.mongo.test", "93.184.216.34", 27017, Tls())
    second = Target("s1.abcde.mongo.test", "93.184.216.35", 27018, Tls())
    assert cluster(both) == (first, record)  # TLS for the member's own name
    assert cluster(both, up=["93.184.216.35"]) == (second, record)
    assert cluster(both, up=[]) == (first, record)  # nobody answers: the driver says so
    assert cluster([("gone.abcde.mongo.test", 27017), both[1]], up=["93.184.216.35"]) == (second, record)
    assert cluster([("gone.abcde.mongo.test", 27017)]) == ("unreachable", record)


def test_a_record_leads_nowhere_its_host_would_not() -> None:
    near = ("s0.abcde.mongo.test", 27017)
    for other in ("s0.elsewhere.test", "s0.xabcde.mongo.test", "abcde.mongo.test", "mongo.test"):
        assert cluster([near, (other, 27017)])[0] == "blocked_address", other
    assert (
        cluster([near, ("inside.abcde.mongo.test", 27017)])[0] == "blocked_address"
    )  # one at a private address
    assert (
        cluster([("mongo.test", 27017)], host="shop.test")[0] == "blocked_address"
    )  # a whole top-level domain
    assert cluster([near, *[("s1.elsewhere.test", 1)] * 12])[0] == "blocked_address"


def test_a_port_is_the_owners_the_records_or_the_usual_one() -> None:
    alone = Target("Cluster0.abcde.mongo.test", "93.184.216.40", 27017, Tls())
    assert cluster([]) == (alone, ["_mongodb._tcp.cluster0.abcde.mongo.test"])
    typed = cluster([("s0.abcde.mongo.test", 27017)], port=27099)
    assert typed == (
        Target("Cluster0.abcde.mongo.test", "93.184.216.40", 27099, Tls()),
        [],
    )  # no record is asked for
    usual = database_reach(DATABASE, (), answers(CLUSTER), usual_port=3306)  # an engine without such records
    with usual(ResolvedConfig({"host": "mongo.test"}, "basic", {})) as target:
        assert target == Target("mongo.test", "93.184.216.41", 3306, Tls())
    with (
        pytest.raises(ConnectorError) as refused,
        database_reach(DATABASE, (), answers(CLUSTER))(ResolvedConfig({"host": "mongo.test"}, "basic", {})),
    ):
        pass
    assert refused.value.reason == "invalid_settings"


class Srv:
    def __init__(self, priority: int, weight: int, port: int, target: str) -> None:
        self.priority, self.weight, self.port = priority, weight, port
        self.target = dns.name.from_text(target)


def test_a_service_record_is_read_in_its_own_order(monkeypatch: pytest.MonkeyPatch) -> None:
    found: Any = [
        Srv(1, 0, 27017, "S2.mongo.test."),
        Srv(0, 1, 27017, "s1.mongo.test."),
        Srv(0, 5, 27018, "s0.mongo.test."),
    ]

    def ask(name: str, kind: str, **_: Any) -> Any:
        assert (name, kind) == ("_mongodb._tcp.mongo.test", "SRV")
        if isinstance(found, Exception):
            raise found
        return found

    monkeypatch.setattr(dns.resolver, "resolve", ask)
    asked = "_mongodb._tcp.mongo.test"
    assert services(asked) == [("s0.mongo.test", 27018), ("s1.mongo.test", 27017), ("s2.mongo.test", 27017)]
    for none in (dns.resolver.NXDOMAIN(), dns.resolver.NoAnswer()):
        found = none
        assert services(asked) == []
    found = dns.exception.Timeout()
    with pytest.raises(OSError, match="Timeout"):
        services(asked)


def test_a_member_is_there_when_it_takes_a_connection() -> None:
    with socket.create_server(("127.0.0.1", 0)) as listener:
        port = listener.getsockname()[1]
        assert dials("127.0.0.1", port)
    assert not dials("127.0.0.1", port)

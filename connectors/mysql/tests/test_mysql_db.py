"""The MySQL connector against a real MySQL (P5-T1c, ADR-0171; Docker): the database contract suite, the cases both
engines share (``mysql_servers.Cases``), and what only MySQL does: a certificate changed while it runs, a server with no
TLS, expression indexes, invisible and generated columns, accounts of the older password kind."""

from __future__ import annotations

import secrets
import socket
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace

import pytest
from mysql_servers import MYSQL_IMAGE, NOW, Cases, Server, Shop, open_shop, read, server

from acquire_worker.egress import database_reach
from acquire_worker.sources import SourceTls
from control_api.certificates_testing import Issued, authority, issue
from dcs_connector_mysql import MySQL
from dcs_connector_sdk.rest import ConnectorError
from dcs_connector_sdk.sql import contract_test
from dcs_connector_sdk.sql.connector import Limits, Target
from dcs_connector_sdk.types import ResolvedConfig

pytestmark = pytest.mark.integration
MORE = [
    """CREATE TABLE corners (
         id int PRIMARY KEY, email varchar(60) NOT NULL, hidden int INVISIBLE, twice int AS (id * 2) VIRTUAL,
         UNIQUE KEY per_email ((lower(email)))
       )""",
    "INSERT INTO corners (id, email, hidden) VALUES (1, 'A@x', 7)",
    "CREATE TABLE loose (email varchar(60) NOT NULL, note text, UNIQUE KEY per_email ((lower(email))))",
    "INSERT INTO loose VALUES ('a@x', 'one'), ('b@x', 'two')",
]


@pytest.fixture(scope="module")
def shop() -> Iterator[Shop]:
    with server(MYSQL_IMAGE) as running:
        yield open_shop(running, MySQL(running.reach).spec()["database"]["snippet"]["text"], MORE)


def test_mysql_keeps_the_database_contract(shop: Shop) -> None:
    def touch(n: int) -> None:
        shop.server.run([f"UPDATE orders SET updated_at = '2037-01-01' ORDER BY id LIMIT {n}"], "shop")

    def alter() -> None:
        shop.server.run(
            [
                "SET SESSION lock_wait_timeout = 5",
                "ALTER TABLE orders ADD COLUMN extra int",
                "ALTER TABLE orders DROP COLUMN extra",
            ],
            "shop",
        )

    fixture = contract_test.Fixture(
        cfg=shop.reader,
        reach=shop.server.reach,
        stream="orders",
        cursor="updated_at",
        touch=touch,
        owner=shop.owner,
        alter=alter,
    )
    assert contract_test.run(MySQL, fixture, now=NOW) == []


class TestMySQL(Cases):
    CONNECTOR = MySQL


def test_what_only_mysql_has(shop: Shop) -> None:
    connector = MySQL(shop.server.reach, clock=lambda: NOW)
    found = {t.table: t for t in connector.discover(shop.reader)}
    assert found["corners"].primary_key == ("id",)
    assert [c.name for c in found["corners"].columns] == ["id", "email", "hidden", "twice"]
    assert read(connector, shop.reader, "corners") == [{"id": 1, "email": "A@x", "hidden": 7, "twice": 2}]
    assert found["loose"].primary_key == ()  # an index over an expression is no key
    assert len(read(connector, shop.reader, "loose")) == 2


def test_both_kinds_of_password_sign_in(shop: Shop) -> None:
    """``caching_sha2_password`` asks for the password itself the first time, over TLS alone; the older kind, which many
    old servers keep, never."""
    password = secrets.token_urlsafe(12) + "é"
    shop.server.run(
        [
            f"CREATE USER fresh@'%' IDENTIFIED WITH caching_sha2_password BY '{password}'",
            f"CREATE USER aged@'%' IDENTIFIED WITH sha256_password BY '{password}'",
            "GRANT SELECT ON shop.* TO fresh@'%', aged@'%'",
        ]
    )
    for who in ("fresh", "aged"):
        cfg = ResolvedConfig(shop.reader.settings, "basic", {"user": who, "password": password})
        for _ in range(2):  # and once more, from the server's cache
            assert MySQL(shop.server.reach).check(cfg).ok, who


# ------------------------------------------------------------------------------------------------- TLS


def trusting(shop: Shop, tls: SourceTls | None, host: str = "db.shop.example") -> MySQL:
    """The connector behind the worker's own way to a database: ``host`` resolves to the server, which the guard takes
    for a public one."""

    @contextmanager
    def reach(cfg: ResolvedConfig) -> Iterator[Target]:
        with database_reach({"hosts": ["host"]}, (), lambda h, p: [(0, 0, 0, "", ("93.184.216.34", p))], tls)(
            ResolvedConfig({**cfg.settings, "host": host}, "basic", {})
        ) as target:
            yield replace(target, address=socket.gethostbyname(shop.server.host))

    return MySQL(reach, clock=lambda: NOW, limits=Limits(connect_timeout_s=10))


def outcome(shop: Shop, tls: SourceTls | None, host: str = "db.shop.example") -> str:
    result = trusting(shop, tls, host).check(shop.reader)
    return "ok" if result.ok else str(result.reason)


def shown(shop: Shop) -> bytes | None:
    try:
        return trusting(shop, None).server_certificate(shop.reader)
    except ConnectorError:
        return None


def until(true: Callable[[], bool]) -> None:
    for _ in range(100):
        if true():
            return
        time.sleep(0.1)
    raise AssertionError("the server did not take its new settings")


@contextmanager
def showing(shop: Shop, issued: Issued, signer: Issued) -> Iterator[None]:
    """The server with ``issued`` for its certificate, until it is as it was before. MySQL looks for ``signer`` too."""
    folder = f"/tmp/dcs-tls-{secrets.token_hex(4)}"  # noqa: S108 - in the test's own container
    lines = [
        f"mkdir -p {folder}",
        f"printf %s '{issued.pem}' > {folder}/s.crt",
        f"printf %s '{issued.key_pem}' > {folder}/s.key",
        f"printf %s '{signer.pem}' > {folder}/ca.crt",
        f"chown -R mysql {folder}",
    ]
    done = shop.server.container.exec(["sh", "-c", " && ".join(lines)])
    assert done.exit_code == 0, done.output
    before = shown(shop)
    try:
        use_certificate(shop.server, f"{folder}/s.crt", f"{folder}/s.key", f"{folder}/ca.crt")
        until(lambda: shown(shop) == issued.der)
        yield
    finally:
        use_certificate(shop.server)
        until(lambda: shown(shop) == before)


def use_certificate(
    running: Server, cert: str = "server-cert.pem", key: str = "server-key.pem", ca: str = "ca.pem"
) -> None:
    """Those MySQL made for itself, unless others are named."""
    running.run(
        [f"SET GLOBAL ssl_ca = '{ca}', ssl_cert = '{cert}', ssl_key = '{key}'", "ALTER INSTANCE RELOAD TLS"]
    )


def test_a_server_is_trusted_by_what_its_owner_chose(shop: Shop) -> None:
    ca, alone = authority(), issue("stone-01")  # signed itself, naming no host
    signed = ca.server("db.shop.example")
    own, its_alone = SourceTls("ca", ca.pem), SourceTls("ca", ca.pem, check_name=False)
    with showing(shop, signed, ca):
        assert outcome(shop, own) == "ok"
        assert outcome(shop, None) == "tls_failed"  # no public CA signed it
        assert outcome(shop, SourceTls("ca", authority().pem)) == "tls_failed"  # another CA of the same name
        assert outcome(shop, own, host="other.example") == "tls_failed"
        assert outcome(shop, its_alone, host="other.example") == "ok"  # a CA that signs this server alone
        assert outcome(shop, SourceTls("pinned", signed.pem, check_name=False)) == "ok"  # whoever signed it
    with showing(shop, alone, alone):
        assert outcome(shop, SourceTls("pinned", alone.pem, check_name=False)) == "ok"
        assert outcome(shop, SourceTls("pinned", signed.pem, check_name=False)) == "tls_failed"
        assert outcome(shop, own) == "tls_failed"


def test_the_certificate_mysql_makes_for_itself_can_be_pinned(shop: Shop) -> None:
    from cryptography import x509
    from cryptography.hazmat.primitives.serialization import Encoding

    der = shown(shop)
    assert der is not None
    pem = x509.load_der_x509_certificate(der).public_bytes(Encoding.PEM).decode("ascii")
    assert outcome(shop, SourceTls("pinned", pem, check_name=False)) == "ok"
    assert outcome(shop, None) == "tls_failed"


def test_a_server_without_tls_is_refused_unless_tunnelled(shop: Shop) -> None:
    shop.server.run(
        ["SET GLOBAL ssl_cert = '', ssl_key = ''", "ALTER INSTANCE RELOAD TLS NO ROLLBACK ON ERROR"]
    )
    try:
        until(lambda: shown(shop) is None)
        assert outcome(shop, None) == "tls_failed"
        # a new account's password goes under the server's own key, as there is no TLS to carry it
        plain = {"user": "plain", "password": secrets.token_urlsafe(12)}
        shop.server.run(
            [
                f"CREATE USER plain@'%' IDENTIFIED BY '{plain['password']}'",
                "GRANT SELECT ON shop.* TO plain@'%'",
            ]
        )
        cfg = ResolvedConfig(shop.reader.settings, "basic", plain)
        assert MySQL(shop.server.reach).check(cfg).ok
    finally:
        use_certificate(shop.server)
        until(lambda: shown(shop) is not None)

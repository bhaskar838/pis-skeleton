"""The gate between Microsoft's driver and an owner's server (ADR-0186 §2): what it takes a server's words for, whom it
connects to and whom it trusts. The driver here is the real one; the server is ``tds_server``."""

from __future__ import annotations

import itertools
import random
import socket
import ssl
import struct
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from typing import Any

import pyodbc
import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from tds_server import (
    LOGIN7,
    NOT_SUPPORTED,
    OFF,
    ON,
    PRELOGIN,
    REQUIRED,
    RESPONSE,
    WELCOME,
    Refused,
    Rows,
    answer,
    done,
    env_change,
    partner,
    prelogin,
    refusal,
    routing,
    serving,
    token,
)

from acquire_worker.egress import database_reach
from acquire_worker.sources import SourceTls
from control_api.certificates_testing import Issued, authority, issue
from dcs_connector_mssql import SqlServer
from dcs_connector_mssql.gate import (
    PACKET,
    Answers,
    Gate,
    ProtocolError,
    RedirectedError,
    SilentError,
    admitted,
    greeted,
    greeting,
    message,
    packets,
    whole,
)
from dcs_connector_sdk.rest import ConnectorError
from dcs_connector_sdk.sql.connector import Limits, Target, Tls
from dcs_connector_sdk.types import ResolvedConfig

CFG = ResolvedConfig(
    {"host": "db.example.com", "port": 1433, "database": "shop"},
    "basic",
    {"user": "dcs_reader", "password": "a-password-of-some-length"},
)
ONE = Rows([("n", int)], [(1,)])
SPEC: Any = {"hosts": ["host"]}


def tunnelled(port: int, **limits: Any) -> SqlServer:
    """The connector at the near end of a tunnel to ``port``."""

    @contextmanager
    def there(cfg: ResolvedConfig) -> Iterator[Target]:
        yield Target("db.internal", "127.0.0.1", port, Tls("none"))

    return SqlServer(there, limits=Limits(**{"connect_timeout_s": 5, "statement_timeout_s": 5, **limits}))


# ------------------------------------------------------------------------------------------------- the protocol


def reading(data: bytes, step: int = 7) -> Any:
    parts = iter([data[at : at + step] for at in range(0, len(data), step)])
    return lambda: next(parts, b"")


def test_a_message_is_cut_into_packets_and_put_together_again() -> None:
    long = bytes(range(256)) * 40
    raw = packets(LOGIN7, long)
    assert len(raw) == len(long) + 8 * 3 and struct.unpack(">H", raw[2:4])[0] == PACKET
    assert [raw[1], raw[PACKET + 1], raw[2 * PACKET + 1]] == [0, 0, 1]  # only the last one ends it
    held = bytearray()
    assert message(reading(raw + packets(RESPONSE, b""), 50_000), held) == (LOGIN7, long, raw)
    assert message(lambda: b"", held) == (RESPONSE, b"", packets(RESPONSE, b""))  # it had come with the first


@pytest.mark.parametrize(
    ("said", "error"),
    [
        (b"", ConnectionResetError),
        (packets(RESPONSE, b"x" * 50)[:-1], ConnectionResetError),
        (b"\x04\x01\x00\x07\0\0\0\0", ProtocolError),  # a packet shorter than its own header
        (b"\x04\x00\x10\x00".ljust(4096, b"\0") * 17, ProtocolError),  # one that does not end
    ],
)
def test_what_is_no_message_is_refused(said: bytes, error: type[Exception]) -> None:
    with pytest.raises(error):
        message(reading(said, 4096), bytearray())


def test_a_greeting_says_a_version_and_how_to_encrypt() -> None:
    assert greeted(greeting(ON, b"\x10\0\x03\xe8\0\0")) == (b"\x10\0\x03\xe8\0\0", ON)
    assert greeted(prelogin(REQUIRED)) == (b"\x10\0\x03\xe8\0\0", REQUIRED)


@pytest.mark.parametrize(
    "said",
    [
        b"",
        b"\xff",
        b"\0\0",
        b"HTTP/1.1 400 Bad Request\r\n\r\n",
        greeting(ON)[:-7],
        b"\x01\0\x06\0\x01\xff\x01",
    ],
)
def test_what_is_no_greeting_is_refused(said: bytes) -> None:
    with pytest.raises(ProtocolError):
        greeted(said)


FEATURES = b"\xae" + b"\x01" + struct.pack("<I", 3) + b"abc" + b"\x0a" + struct.pack("<I", 1) + b"\x01\xff"


def test_an_answer_to_a_sign_in_passes_as_it_is_but_for_a_mirrors_name() -> None:
    every = WELCOME + FEATURES + b"\xee" + struct.pack("<I", 2) + b"xy" + done()
    assert admitted(every) == every
    assert admitted(refusal(Refused(18456, 14))) == refusal(Refused(18456, 14))
    assert admitted(WELCOME + partner("mirror.example") + done()) == WELCOME + done()
    assert admitted(b"") == b""


@pytest.mark.parametrize("kind", [20, 21])
def test_a_server_that_names_another_address_is_not_passed_on(kind: int) -> None:
    with pytest.raises(RedirectedError):
        admitted(WELCOME + routing("169.254.169.254", 80, kind) + done())


@pytest.mark.parametrize(
    "answer",
    [
        b"\x42" + done(),  # a token no sign-in is answered with
        WELCOME[:-1],
        b"\xe3\xff\xff\x14",  # longer than it is
        b"\xe3",
        b"\xae\x01\xff\xff\xff\xff",
        b"\xae\x01\x00\x00\x00\x00",  # a list of features without its end
        done()[:5],
    ],
)
def test_an_answer_dcs_cannot_read_is_not_passed_on(answer: bytes) -> None:
    with pytest.raises(ProtocolError):
        admitted(answer)


@pytest.mark.parametrize("step", [1, 7, PACKET, 3 * PACKET])
def test_a_packet_is_sent_whole_and_by_itself_however_it_comes(step: int) -> None:
    said, held, sent = packets(1, bytes(range(256)) * 40) + packets(6, b""), bytearray(), list[bytes]()
    for at in range(0, len(said), step):
        held += said[at : at + step]
        sent += whole(held)
    assert not held and b"".join(sent) == said
    assert [len(packet) for packet in sent] == [PACKET, PACKET, 10_240 - 2 * (PACKET - 8) + 8, 8]


def test_answers_are_followed_however_they_are_cut() -> None:
    dice = random.Random(186)
    for _ in range(200):
        messages = [packets(RESPONSE, bytes(dice.randrange(9_000))) for _ in range(dice.randint(1, 4))]
        ends, stream = {0}, b""
        for one in messages:
            stream += one
            ends.add(len(stream))
        answers, at = Answers(), 0
        assert answers.over
        while at < len(stream):
            step = dice.choice((1, 3, 8, 100, 5_000, 20_000))
            answers.feed(stream[at : at + step])
            at = min(at + step, len(stream))
            assert answers.over == (at in ends)
    with pytest.raises(ProtocolError):
        Answers().feed(b"\x04\x01\x00\x03\0\0\0\0")


# ------------------------------------------------------------------------------------------------- who is let in


def test_nobody_is_followed_to_another_address() -> None:
    with (
        serving() as (elsewhere, second),
        serving(welcome=WELCOME + routing("127.0.0.1", elsewhere) + done()) as (port, first),
    ):
        connector = tunnelled(port)
        assert connector.check(CFG).reason == "redirected"
    assert (first.connections, second.connections) == (1, 0)


def test_a_mirror_is_not_turned_to_when_the_server_is_gone() -> None:
    with serving(lambda *_: ONE, welcome=WELCOME + partner("127.0.0.1") + done()) as (port, _):
        assert tunnelled(port).check(CFG).ok


def test_the_gate_takes_one_connection_and_speaks_one_language() -> None:
    with serving() as (port, asked):
        target = Target("db.internal", "127.0.0.1", port, Tls("none"))
        for said, error in (
            (packets(LOGIN7, b"x"), ProtocolError),  # no greeting
            (packets(PRELOGIN, greeting(OFF)) + packets(1, b"SELECT 1"), ProtocolError),  # no sign-in
            (b"GET / HTTP/1.1\r\n\r\n", ConnectionResetError),  # a packet, by its look, and never whole
            (b"", ConnectionResetError),
        ):
            gate = Gate(target, patience_s=3, silence_s=3)
            with socket.create_connection(("127.0.0.1", gate.port), 3) as sock:
                sock.sendall(said)
                sock.shutdown(socket.SHUT_WR)
                while sock.recv(4096):
                    pass
            assert isinstance(gate.fault, error), said
            with pytest.raises(OSError):
                socket.create_connection(("127.0.0.1", gate.port), 1)
            gate.close()
        assert asked.logins == []
        waiting = Gate(target, patience_s=30, silence_s=30)  # a driver that never comes
        started = time.monotonic()
        waiting.close()
        assert time.monotonic() - started < 5 and not waiting._thread.is_alive()


@pytest.mark.parametrize(
    ("options", "reason"),
    [
        ({"greet": lambda sock: False}, "unreachable"),
        ({"greet": lambda sock: sock.sendall(b"HTTP/1.1 400 Bad Request\r\n\r\n") or False}, "unreachable"),
        ({"greet": lambda sock: sock.sendall(packets(PRELOGIN, greeting(ON))) or False}, "unreachable"),
        ({"encryption": OFF}, "unreachable"),  # not an answer to a client that asks for encryption
        ({"welcome": b"\x42\x42"}, "unreachable"),
        ({"welcome": refusal(Refused(18456, 14))}, "unauthorized"),
        ({"welcome": refusal(Refused(4060)) + refusal(Refused(18456, 14))}, "not_found"),
        ({"welcome": refusal(Refused(40615))}, "forbidden"),
        ({"welcome": refusal(Refused(10928))}, "rate_limited"),
        ({"welcome": refusal(Refused(17809, 20))}, "rate_limited"),
    ],
)
def test_a_server_that_lets_nobody_in_says_why(options: dict[str, Any], reason: str) -> None:
    with serving(**options) as (port, _):
        assert tunnelled(port).check(CFG).reason == reason


def test_a_server_too_old_for_the_driver_is_said_to_be() -> None:
    with serving(version=b"\x08\0\x07\xf7\0\0") as (port, _):  # SQL Server 2000
        assert tunnelled(port).check(CFG).reason == "version_unsupported"


# ------------------------------------------------------------------------------------------------- silences


@pytest.mark.parametrize("moment", ["greeting", "sign-in"])
def test_a_server_that_says_nothing_is_given_up(moment: str) -> None:
    def silent(sock: socket.socket) -> bool:
        if moment == "sign-in":
            sock.recv(4096)
            sock.sendall(packets(RESPONSE, prelogin(NOT_SUPPORTED)))
            sock.recv(4096)
        time.sleep(4)
        return False

    with serving(greet=silent) as (port, _):
        started = time.monotonic()
        assert (
            tunnelled(port, connect_timeout_s=1, statement_timeout_s=300).check(CFG).reason == "unreachable"
        )
        assert time.monotonic() - started < 3.5


def test_a_statement_past_its_time_is_ended_by_the_driver() -> None:
    """The server answers the driver's word to stop: the session is still one."""
    with serving(lambda *_: ONE, slow_s=3) as (port, asked):
        started = time.monotonic()
        assert tunnelled(port, statement_timeout_s=1).check(CFG).reason == "timed_out"
        assert time.monotonic() - started < 6
    assert asked.attentions == 1


def test_a_server_that_never_ends_its_rows_is_left() -> None:
    whole = packets(RESPONSE, answer(Rows([("t", str)], [("x" * 300,)] * 200)))
    with serving(lambda *_: whole[: PACKET * 8]) as (port, _):
        connector, started = tunnelled(port, statement_timeout_s=1), time.monotonic()
        with pytest.raises(DBAPIError) as left, connector.session(CFG) as conn:
            conn.execute(text("SELECT t FROM long")).all()
        assert connector.reason_for(left.value) == "timed_out" and time.monotonic() - started < 6


@pytest.mark.parametrize("mute", ["sp_datatype_info", "begin", "rollback"])
def test_a_server_that_falls_silent_between_statements_is_left(
    mute: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("dcs_connector_mssql.connector.GRACE_S", 0.5)
    with serving(lambda *_: ONE, mute=mute) as (port, _):
        connector, started = tunnelled(port, statement_timeout_s=1), time.monotonic()
        found = connector.check(CFG)
        assert time.monotonic() - started < 6
        if mute == "sp_datatype_info":  # asked as the driver connects, when it has no limit of its own yet
            assert connector._gate is not None and isinstance(connector._gate.fault, SilentError)
    assert found.reason == "timed_out"


def test_other_work_goes_on_while_the_driver_waits() -> None:
    """The gate is a thread beside the driver: were the driver to hold Python while it waits, neither would move."""
    beats: list[float] = []
    over = threading.Event()

    def heart() -> None:
        while not over.wait(0.01):
            beats.append(time.monotonic())

    beating = threading.Thread(target=heart)
    with serving(lambda *_: ONE, slow_s=0.4) as (port, _):
        beating.start()
        assert tunnelled(port).check(CFG).ok
        over.set()
        beating.join()
    assert max(b - a for a, b in itertools.pairwise(beats)) < 0.3


def test_a_statement_of_many_packets_arrives() -> None:
    """A table of many columns, or with a long key, is asked for in more than a packet has room for."""
    asks = "SELECT n FROM long WHERE n NOT IN (" + ", ".join(str(n) for n in range(5_000)) + ")"
    context = authority().server("db.internal").server_context()
    with serving(lambda *_: ONE, context=context) as (port, asked), tunnelled(port).session(CFG) as conn:
        assert conn.execute(text(asks)).scalar_one() == 1
        assert conn.execute(text("SELECT n FROM short")).scalar_one() == 1
    assert [said for said, _ in asked.statements][-2:] == [asks, "SELECT n FROM short"]


def test_a_large_answer_passes_whole() -> None:
    rows = [(n, "नमस्ते " * 60) for n in range(1_000)]
    ca = authority()
    with (
        serving(
            lambda *_: Rows([("n", int), ("t", str)], rows), context=ca.server("db.internal").server_context()
        ) as (port, _),
        tunnelled(port).session(CFG) as conn,
    ):
        assert [tuple(row) for row in conn.execute(text("SELECT n, t FROM long"))] == rows


# ------------------------------------------------------------------------------------------------- TLS


@contextmanager
def nearby(port: int, tls: SourceTls | None = None, host: str = "db.shop.example") -> Iterator[SqlServer]:
    """The connector behind the worker's own way to a database: ``host`` resolves to this machine, which the guard
    takes for a public one."""

    @contextmanager
    def there(cfg: ResolvedConfig) -> Iterator[Target]:
        lookup = lambda h, p: [(0, 0, 0, "", ("93.184.216.34", p))]  # noqa: E731
        with database_reach(SPEC, (), lookup, tls)(
            ResolvedConfig({**cfg.settings, "host": host, "port": port}, "basic", {})
        ) as target:
            yield replace(target, address="127.0.0.1")

    yield SqlServer(there, limits=Limits(connect_timeout_s=5))


def met(issued: Issued, tls: SourceTls | None, host: str = "db.shop.example") -> str:
    """What becomes of a server that shows ``issued`` when the worker trusts ``tls``; and nothing of the sign-in
    reaches one that is not trusted."""
    with (
        serving(lambda *_: ONE, context=issued.server_context()) as (port, asked),
        nearby(port, tls, host) as connector,
    ):
        found = connector.check(CFG)
    assert found.ok == bool(asked.logins)
    return "ok" if found.ok else str(found.reason)


def test_a_server_is_trusted_by_what_its_owner_chose_and_nothing_else() -> None:
    ca, alone = authority(), issue("stone-01")  # signed itself, naming no host
    signed = ca.server("db.shop.example")
    own, its_alone = SourceTls("ca", ca.pem), SourceTls("ca", ca.pem, check_name=False)
    assert met(signed, own) == "ok"
    assert met(signed, None) == "tls_failed"  # no public CA signed it
    assert met(signed, SourceTls("ca", authority().pem)) == "tls_failed"  # another CA of the same name
    assert met(signed, own, host="other.example") == "tls_failed"
    assert met(signed, its_alone, host="other.example") == "ok"  # a CA that signs this server alone
    assert met(ca.server("db.shop.example", days=-1), own) == "tls_failed"
    assert met(alone, SourceTls("pinned", alone.pem, check_name=False)) == "ok"
    assert met(alone, SourceTls("ca", alone.pem)) == "tls_failed"  # it names no host


def test_a_pinned_certificate_is_that_one_whoever_signed_it() -> None:
    assert SqlServer.PINS_ANY
    ca = authority()
    signed, another = ca.server("db.shop.example"), ca.server("db.shop.example")
    assert met(signed, SourceTls("pinned", signed.pem, check_name=False)) == "ok"
    assert met(another, SourceTls("pinned", signed.pem, check_name=False)) == "tls_failed"
    # pinning a CA is not trusting what it signs
    assert met(signed, SourceTls("pinned", ca.pem, check_name=False)) == "tls_failed"


def test_a_server_with_no_tls_is_told_nothing() -> None:
    with serving(lambda *_: ONE) as (port, asked), nearby(port) as connector:
        assert connector.check(CFG).reason == "tls_failed"
    assert (asked.connections, asked.logins) == (1, [])


def test_inside_a_tunnel_tls_is_made_where_there_is_any() -> None:
    """Many a server lets nobody in without it, and shows a certificate it made itself at its last start."""
    alone = issue("SSL_Self_Signed_Fallback")
    old = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    alone_context = alone.server_context()
    assert alone_context.minimum_version >= old.minimum_version
    for encryption in (ON, REQUIRED):
        with serving(lambda *_: ONE, context=alone_context, encryption=encryption) as (port, asked):
            assert tunnelled(port).check(CFG).ok
        assert len(asked.logins) == 1


def test_the_servers_certificate_is_shown_before_it_is_trusted() -> None:
    signed = authority().server("db.example.com")
    with serving(context=signed.server_context()) as (port, asked):
        assert tunnelled(port).server_certificate(CFG) == signed.der
    assert asked.logins == []  # nobody signed in to see it
    for options, reason in (({}, "tls_failed"), ({"greet": lambda sock: False}, "unreachable")):
        with serving(**options) as (port, _), pytest.raises(ConnectorError) as refused:  # type: ignore[arg-type]
            tunnelled(port).server_certificate(CFG)
        assert refused.value.reason == reason


def test_a_server_that_breaks_off_its_tls_is_not_believed() -> None:
    signed = authority().server("db.internal")

    def garbled(sock: socket.socket) -> bool:
        sock.recv(4096)
        sock.sendall(packets(RESPONSE, prelogin(ON)))
        sock.recv(4096)
        sock.sendall(packets(PRELOGIN, b"\x15\x03\x03\x00\x02\x02\x28"))  # an alert: no handshake
        return False

    with serving(context=signed.server_context(), greet=garbled) as (port, _):
        assert tunnelled(port).check(CFG).reason == "tls_failed"


def test_the_driver_is_the_one_the_image_carries() -> None:
    assert "ODBC Driver 18 for SQL Server" in pyodbc.drivers()  # scripts/install_msodbcsql.sh
    assert env_change(1, b"")[0] == 0xE3 and token(0xAA, b"")[0] == 0xAA

"""The SSH tunnel to an owner's database (P5-T2b, ADR-0175), against an SSH server beside it: what it carries, whom it
trusts, what it says of itself, and why it was not let through."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import os
import socket
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import asyncssh
import pytest

from acquire_worker.credentials import key_pair
from acquire_worker.sources import SourceSsh, SourceTls
from acquire_worker.ssh_testing import Bastion, ask, bastion, digest, line_of, new_host_key, reason, served
from acquire_worker.tunnel import ALGORITHMS, algorithms, shown_host_key, tunnel_reach
from control_api.certificates_testing import authority
from control_api.ssh import authorized_key
from dcs_connector_sdk.rest import ConnectorError
from dcs_connector_sdk.sql.base import Target, Tls
from dcs_connector_sdk.types import ResolvedConfig
from dcs_contracts.connector_spec import ConnectorSpec

HERE = "127.0.0.1"
HOST = "bastion.shop.example"
DB = ("db.shop.internal", 5432)
SPEC: ConnectorSpec = {"hosts": ["host"]}  # type: ignore[typeddict-item]
CFG = ResolvedConfig({"host": DB[0], "port": DB[1]}, "basic", {})
PRIVATE, PUBLIC = key_pair("ed25519")
LINE = authorized_key("postgres", dict(CFG.settings), PUBLIC) or ""


def here(host: str, port: int) -> list[tuple[Any, ...]]:
    return [(0, 0, 0, "", (HERE, port))]


def through(
    gate: Bastion, user: str = "dcs", key: str = PRIVATE, host_key: str | None = "", **more: Any
) -> contextlib.AbstractContextManager[Target]:
    confirmed = line_of(gate.host_keys[0]) if host_key == "" else host_key
    ssh = SourceSsh(HOST, gate.port, user, confirmed)
    options = {"timeout_s": 5, "private_hosts": (HOST,), "resolver": here} | more
    return tunnel_reach(SPEC, ssh, key, **options)(CFG)


def test_what_a_driver_says_is_carried_whole_both_ways_and_the_way_closes_after() -> None:
    data = os.urandom(3_000_000)
    with served(digest) as db, bastion(LINE, {DB: db}) as gate:
        with through(gate) as target:
            assert (target.host, target.address, target.tls) == (DB[0], HERE, Tls("none"))
            port = target.port
            assert ask(target, data) == hashlib.sha256(data).digest()
            said: list[bytes] = []
            threads = [
                threading.Thread(target=lambda n=n: said.append(ask(target, bytes([n])))) for n in range(8)
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            assert sorted(said) == sorted(hashlib.sha256(bytes([n])).digest() for n in range(8))
        with pytest.raises(OSError):
            socket.create_connection((HERE, port), timeout=1)
    assert gate.users == ["dcs"] and gate.asked == [DB] * 9  # one sign-in, nowhere but the database


def test_the_database_is_found_at_the_engines_usual_port_and_trusted_as_its_owner_chose() -> None:
    ca = authority()
    with served(digest) as db, bastion(LINE, {DB: db}) as gate:
        ssh = SourceSsh(HOST, gate.port, "dcs", line_of(gate.host_keys[0]))
        reach = tunnel_reach(
            SPEC,
            ssh,
            PRIVATE,
            timeout_s=5,
            private_hosts=(HOST,),
            resolver=here,
            tls=SourceTls("ca", ca.pem),
            usual_port=DB[1],
        )
        with reach(ResolvedConfig({"host": DB[0]}, "basic", {})) as target:
            assert target.tls.mode == "verify" and target.tls.check_name
            assert target.tls.ca_file is not None and Path(target.tls.ca_file).read_text() == ca.pem
            assert ask(target, b"hello") == hashlib.sha256(b"hello").digest()
        for settings in ({}, {"host": ""}, {"host": DB[0], "port": "5432"}):
            with (
                pytest.raises(ConnectorError, match="invalid_settings"),
                reach(ResolvedConfig(settings, "basic", {})),
            ):
                pass


@pytest.mark.parametrize("algorithm", ["ssh-ed25519", "ecdsa-sha2-nistp256", "ssh-rsa"])
def test_the_server_is_known_by_the_key_its_owner_confirmed(algorithm: str) -> None:
    keys = [new_host_key(a) for a in ("ssh-ed25519", "ecdsa-sha2-nistp256", "ssh-rsa")]
    [confirmed] = [k for k in keys if k.get_algorithm() == algorithm]
    with served(digest) as db, bastion(LINE, {DB: db}, keys) as gate:
        with through(gate, host_key=line_of(confirmed)) as target:
            assert ask(target, b"x")
        gate.users.clear()
        assert reason(through(gate, host_key=line_of(new_host_key(algorithm)))) == "ssh_host_key_changed"
        assert reason(through(gate, host_key=None)) == "ssh_host_key_unconfirmed"
        assert reason(through(gate, host_key="not a key")) == "invalid_settings"
        assert gate.users == []  # nobody was told who DCS is


def test_a_server_that_lost_the_kind_of_key_confirmed_is_another_server() -> None:
    with bastion(LINE, host_keys=[new_host_key("ecdsa-sha2-nistp256")]) as gate:
        assert reason(through(gate, host_key=line_of(new_host_key()))) == "ssh_host_key_changed"


def test_what_is_asked_of_a_server_begins_with_the_confirmed_kind() -> None:
    for name, first in (("ssh-ed25519", 1), ("ecdsa-sha2-nistp384", 1), ("ssh-rsa", 2)):
        asked = algorithms(new_host_key(name))
        assert sorted(asked) == sorted(ALGORITHMS)
        assert all(a.startswith("rsa-sha2" if first == 2 else name) for a in asked[:first])


def test_a_key_the_server_does_not_know_is_refused() -> None:
    with bastion(LINE) as gate:
        other, _ = key_pair("ed25519")
        assert reason(through(gate, key=other)) == "ssh_refused"
        assert gate.signed_in == 0
        assert reason(through(gate, key="-----BEGIN NOTHING-----")) == "invalid_settings"


def test_why_the_server_opened_no_way_to_the_database() -> None:
    elsewhere = LINE.replace(DB[0], "other.shop.internal")
    with bastion(elsewhere) as gate:
        assert reason(through(gate)) == "ssh_forward_refused"
    with bastion(LINE.replace("restrict,port-forwarding", "no-port-forwarding")) as gate:
        assert reason(through(gate)) == "ssh_forward_refused"
    with bastion(LINE) as gate:  # a name it does not know
        assert reason(through(gate)) == "ssh_database_unreachable"
    with socket.create_server((HERE, 0)) as closed:
        port = closed.getsockname()[1]
    with bastion(LINE, {DB: port}) as gate:  # nothing listens there
        assert reason(through(gate)) == "ssh_database_unreachable"


def test_a_driver_that_gives_up_first_gave_up_on_the_database() -> None:
    def hurried(target: Target) -> None:
        with socket.create_connection((target.address, target.port), timeout=0.3) as conn:
            conn.recv(1)

    with bastion(LINE) as gate:
        gate.silent = True
        assert reason(through(gate), hurried) == "ssh_database_unreachable"


def test_a_failure_of_the_databases_own_stays_its_own() -> None:
    def refused(target: Target) -> None:
        ask(target, b"a wrong password")
        raise ConnectorError("unauthorized")

    with served(digest) as db, bastion(LINE, {DB: db}) as gate:
        assert reason(through(gate), refused) == "unauthorized"


def test_a_server_that_goes_away_ends_the_connections_through_it() -> None:
    with served(lambda conn: conn.recv(1) and None) as db, contextlib.ExitStack() as stack:
        gate = stack.enter_context(bastion(LINE, {DB: db}))

        def outlived(target: Target) -> None:
            with socket.create_connection((target.address, target.port), timeout=10) as conn:
                wait_for(lambda: gate.asked == [DB])
                stack.close()
                assert conn.recv(1) == b""  # the driver sees its connection end
            raise ConnectorError("unreachable")

        assert reason(through(gate), outlived) == "ssh_unreachable"


def wait_for(done: Callable[[], bool]) -> None:
    for _ in range(500):
        if done():
            return
        time.sleep(0.01)
    raise AssertionError("it never came to be")


def speaks(words: bytes) -> Callable[[socket.socket], None]:
    def answer(conn: socket.socket) -> None:
        conn.sendall(words)
        conn.recv(65_536)

    return answer


@pytest.mark.parametrize("words", [b"HTTP/1.1 400 Bad Request\r\n\r\n", b""])
def test_what_is_no_ssh_server_is_out_of_reach(words: bytes) -> None:
    with served(speaks(words)) as port:
        ssh = SourceSsh(HOST, port, "dcs", line_of(new_host_key()))
        reach = tunnel_reach(SPEC, ssh, PRIVATE, timeout_s=1, private_hosts=(HOST,), resolver=here)
        assert reason(reach(CFG)) == "ssh_unreachable"
        with pytest.raises(ConnectorError, match="ssh_unreachable"):
            asyncio.run(shown_host_key(ssh, 1, (HOST,), here))


def test_the_server_goes_through_the_egress_guard() -> None:
    ssh = SourceSsh(HOST, 22, "dcs", line_of(new_host_key()))

    def inside(host: str, port: int) -> list[tuple[Any, ...]]:
        return [(0, 0, 0, "", ("10.0.0.9", port))]

    def nowhere(host: str, port: int) -> list[tuple[Any, ...]]:
        raise socket.gaierror("no such name")

    for resolver, expected in ((inside, "blocked_address"), (nowhere, "ssh_unreachable")):
        assert reason(tunnel_reach(SPEC, ssh, PRIVATE, timeout_s=1, resolver=resolver)(CFG)) == expected
        with pytest.raises(ConnectorError, match=expected):
            asyncio.run(shown_host_key(ssh, 1, (), resolver))


def test_a_host_key_is_shown_without_signing_in() -> None:
    rsa, ed25519 = new_host_key("ssh-rsa"), new_host_key()
    with bastion(LINE, host_keys=[rsa, ed25519]) as gate:
        ssh = SourceSsh(HOST, gate.port, "dcs")
        assert asyncio.run(shown_host_key(ssh, 5, (HOST,), here)) == line_of(ed25519)  # the best it has
        assert gate.users == []
    with bastion(LINE, host_keys=[rsa]) as gate:
        shown = asyncio.run(shown_host_key(SourceSsh(HOST, gate.port, "dcs"), 5, (HOST,), here))
        assert shown == line_of(rsa) and shown.startswith("ssh-rsa ")


def test_nothing_of_this_machines_own_ssh_is_used(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Neither its configuration file, which could send DCS elsewhere, nor its keys and agent."""
    home = tmp_path / ".ssh"
    home.mkdir()
    (home / "config").write_text("Host *\n  User root\n  Port 1\n  ProxyCommand false\n")
    mine = new_host_key()
    (home / "id_ed25519").write_bytes(mine.export_private_key())
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("SSH_AUTH_SOCK", str(tmp_path / "agent"))
    with served(digest) as db, bastion(LINE, {DB: db}) as gate:
        with through(gate) as target:
            assert ask(target, b"x")
        assert gate.users == ["dcs"]
    with bastion(line_of(mine)) as gate:  # it would let this machine's own key in
        assert reason(through(gate)) == "ssh_refused"


def test_no_log_line_says_where_or_who(caplog: pytest.LogCaptureFixture) -> None:
    logging.getLogger("asyncssh").setLevel(logging.WARNING)  # as the module leaves it
    with caplog.at_level(logging.INFO), served(digest) as db, bastion(LINE, {DB: db}) as gate:
        with through(gate) as target:
            ask(target, b"x")
        reason(through(gate, host_key=line_of(new_host_key())))
    with caplog.at_level(logging.INFO), bastion(LINE) as gate:
        reason(through(gate))
    said = caplog.text
    assert not any(word in said for word in (HOST, DB[0], "dcs@", HERE)), said


def test_a_key_pair_is_one_openssh_reads() -> None:
    assert asyncssh.import_private_key(PRIVATE).export_public_key().decode().split()[:2] == PUBLIC.split()[:2]

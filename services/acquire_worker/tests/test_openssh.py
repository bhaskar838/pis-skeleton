"""The tunnel and the line DCS asks an owner to add, on a real OpenSSH server (P5-T2b, ADR-0175): this machine's own
``sshd``, run by whoever runs the tests, on a port of its own. Skipped where there is none."""

from __future__ import annotations

import asyncio
import getpass
import os
import shutil
import socket
import subprocess
import time
from collections.abc import Iterator
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path

import asyncssh
import pytest

from acquire_worker.credentials import key_pair
from acquire_worker.sources import SourceSsh
from acquire_worker.ssh_testing import ask, digest, line_of, new_host_key, reason, served
from acquire_worker.tunnel import shown_host_key, tunnel_reach
from control_api.ssh import authorized_key
from dcs_connector_sdk.sql.base import Target
from dcs_connector_sdk.types import ResolvedConfig
from dcs_contracts.connector_spec import ConnectorSpec

HERE = "127.0.0.1"
SPEC: ConnectorSpec = {"hosts": ["host"]}  # type: ignore[typeddict-item]
SSHD = shutil.which("sshd", path=f"{os.environ.get('PATH', '')}:/usr/sbin:/usr/local/sbin")

pytestmark = pytest.mark.skipif(
    SSHD is None or os.name != "posix" or os.geteuid() == 0, reason="needs an OpenSSH server and no root"
)


@dataclass
class Gate:
    port: int
    host_key: str
    authorized: Path
    private: str
    public: str

    def lets(self, database: tuple[str, int]) -> None:
        """The owner adds DCS's line for ``database``."""
        line = authorized_key("postgres", {"host": database[0], "port": database[1]}, self.public)
        assert line is not None
        self.authorized.write_text(f"{line}\n")

    def reach(self, to: tuple[str, int], key: str | None = None) -> AbstractContextManager[Target]:
        ssh = SourceSsh("ssh.shop.example", self.port, getpass.getuser(), self.host_key)
        way = tunnel_reach(
            SPEC,
            ssh,
            key or self.private,
            timeout_s=10,
            private_hosts=("ssh.shop.example",),
            resolver=lambda host, port: [(0, 0, 0, "", (HERE, port))],
        )
        return way(ResolvedConfig({"host": to[0], "port": to[1]}, "basic", {}))


def free_port() -> int:
    with socket.create_server((HERE, 0)) as s:
        return int(s.getsockname()[1])


@pytest.fixture(scope="module")
def gate(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Gate]:
    home, port = tmp_path_factory.mktemp("sshd"), free_port()
    # both kinds a server usually has: DCS asks for the one its owner confirmed
    keys = {name: new_host_key(name) for name in ("ssh-ed25519", "ecdsa-sha2-nistp256")}
    for name, key in keys.items():
        key.write_private_key(home / name)
        (home / name).chmod(0o600)
    authorized = home / "authorized_keys"
    authorized.write_text("")
    config = home / "sshd_config"
    lines = [
        f"ListenAddress {HERE}:{port}",
        *(f"HostKey {home / name}" for name in keys),
        f"AuthorizedKeysFile {authorized}",
        "PidFile none",
        "UsePAM no",
        "StrictModes no",  # the folder above the test's is whoever's
        "PasswordAuthentication no",
        "KbdInteractiveAuthentication no",
    ]
    config.write_text("\n".join(lines) + "\n")
    assert SSHD is not None
    log = (home / "log").open("w")
    server = subprocess.Popen([SSHD, "-D", "-e", "-f", str(config)], stdout=log, stderr=log)  # noqa: S603
    try:
        for _ in range(100):
            with socket.socket() as s:
                if s.connect_ex((HERE, port)) == 0:
                    break
            assert server.poll() is None, (home / "log").read_text()
            time.sleep(0.05)
        private, public = key_pair("ed25519")
        yield Gate(port, line_of(keys["ecdsa-sha2-nistp256"]), authorized, private, public)
    finally:
        server.terminate()
        server.wait(10)
        log.close()


def test_dcs_line_lets_it_through_to_the_database_and_nowhere_else(gate: Gate) -> None:
    with served(digest) as db, served(digest) as another:
        gate.lets(("localhost", db))
        with gate.reach(("localhost", db)) as target:
            assert len(ask(target, os.urandom(300_000))) == 32
            assert len(ask(target, b"again")) == 32
        assert reason(gate.reach(("localhost", another))) == "ssh_forward_refused"
    closed = free_port()
    gate.lets(("localhost", closed))
    assert reason(gate.reach(("localhost", closed))) == "ssh_database_unreachable"


def test_a_key_that_is_not_there_is_refused_and_another_server_is_noticed(gate: Gate) -> None:
    gate.lets(("localhost", 5432))
    stranger, _ = key_pair("ed25519")
    assert reason(gate.reach(("localhost", 5432), stranger)) == "ssh_refused"
    confirmed, gate.host_key = gate.host_key, line_of(new_host_key())
    try:
        assert reason(gate.reach(("localhost", 5432))) == "ssh_host_key_changed"
    finally:
        gate.host_key = confirmed


async def test_the_key_it_shows_is_its_own(gate: Gate) -> None:
    ssh = SourceSsh("ssh.shop.example", gate.port, "nobody")
    here = lambda host, port: [(0, 0, 0, "", (HERE, port))]  # noqa: E731
    shown = await shown_host_key(ssh, 10, ("ssh.shop.example",), here)
    assert shown.startswith("ssh-ed25519 ")


async def test_dcs_key_opens_no_shell_and_runs_nothing(gate: Gate) -> None:
    """Whoever takes the key from DCS gets a way to the database's sign-in, and no hold on the server."""
    gate.lets(("localhost", 5432))
    async with asyncssh.connect(
        HERE,
        gate.port,
        username=getpass.getuser(),
        client_keys=[asyncssh.import_private_key(gate.private)],
        known_hosts=None,
        agent_path=None,
        config=None,
    ) as conn:
        for command in ("echo taken", None):
            ran = await asyncio.wait_for(conn.run(command, input="echo taken\n"), 10)
            assert (ran.exit_status, ran.stdout) == (1, "")
        with pytest.raises(asyncssh.Error):
            await asyncio.wait_for(conn.start_sftp_client(), 10)
        with pytest.raises(asyncssh.ChannelOpenError):
            await conn.create_process("echo taken", term_type="xterm")

"""An update of the Bridge Agent from end to end (P5-T4c, plan D7, ADR-0169): the programs themselves, a real Control DB
and releases made by ``scripts/bridge_release.py``. A machine changes over to the release DCS signed; the next one,
which does not run there, is taken back by the machine itself; and the owner and the staff see both."""

from __future__ import annotations

import http.server
import importlib.util
import shutil
import threading
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from typing import Any

import asyncpg
import pytest
from bridge_programs import REPO, Machine, Office, built, relay, until
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from sqlalchemy import select

from control_api import bridge
from control_api.audit import Actor
from control_api.mailer import MemoryMailer
from control_api.models import AuditEvent
from control_api.realtime import MemoryPublisher
from control_api.testing import BRIDGE_RELEASE_KEY, BRIDGE_UPDATE_KEYS

pytestmark = pytest.mark.integration

RELEASES = "/v1/admin/bridge/releases"
HOURS = ("wheels.bridge_update_start_hour", "wheels.bridge_update_end_hour")


def script() -> Any:
    spec = importlib.util.spec_from_file_location("bridge_release", REPO / "scripts" / "bridge_release.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def agent(version: str) -> Path:
    return built("bridge_agent", "./cmd/dcs-bridge", version, BRIDGE_UPDATE_KEYS)


def release(version: str, replaces_from: str, program: Path, folder: Path, downloads: Path) -> dict[str, str]:
    """As staff make one: from the programs, signed with the deployment's key. Its files go to the downloads."""
    programs = folder / f"programs-{version}"
    programs.mkdir()
    for architecture in ("amd64", "arm64"):  # this server's, whichever it is
        shutil.copy(program, programs / f"dcs-bridge_linux_{architecture}")
    tool = script()
    body: dict[str, str] = tool.make(
        version,
        replaces_from,
        programs,
        downloads,
        "test",
        lambda manifest: BRIDGE_RELEASE_KEY.sign(manifest, ec.ECDSA(hashes.SHA256())),
        tool.public_der(BRIDGE_RELEASE_KEY.public_key()),
    )
    return body


@contextmanager
def serving(folder: Path) -> Iterator[str]:
    """The downloads: a folder of files named by their SHA-256."""

    class Quiet(http.server.SimpleHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            pass

    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), partial(Quiet, directory=str(folder))) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        yield f"http://127.0.0.1:{server.server_port}/"
        server.shutdown()


async def test_a_machine_changes_over_and_goes_back_from_what_does_not_work(
    control: Any, cluster: Any, s3_client: Any, s3_container: dict[str, str], tmp_path: Path
) -> None:
    office = await Office.opened(control, cluster, "Updates")
    staff = control.auth(control.tokens.staff("updates", ["staff_ops"], mfa=True))
    downloads, actor = tmp_path / "downloads", Actor.system("test")
    works = release("71.1.0", "71.0.0", agent("71.1.0"), tmp_path, downloads)
    ends = tmp_path / "ends"  # signed, for this machine, and it ends before it has connected
    ends.write_bytes(b"#!/bin/sh\nexit 3\n")
    broken = release("71.2.0", "71.1.0", ends, tmp_path, downloads)
    for body in (works, broken):
        version = (await control.client.post(RELEASES, json=body, headers=staff)).json()["version"]
        rolled_out = await control.client.patch(
            f"{RELEASES}/{version}", json={"rollout_percent": 100}, headers=staff
        )
        assert rolled_out.status_code == 200, rolled_out.text
    for hour in HOURS:  # the same hour: at any time of the day
        await control.state.config.set(hour, 6, actor=actor)

    async def standing() -> tuple[str, str | None, str | None]:
        conn = await asyncpg.connect(cluster.admin_url.rsplit("/", 1)[0] + "/dcs_control")
        try:
            row = await conn.fetchrow(
                "SELECT version, update_version, update_phase FROM bridge_agent WHERE org_id = $1",
                uuid.UUID(office.org["id"]),
            )
        finally:
            await conn.close()
        return tuple(row) if row is not None else ("", None, None)

    async def went_back() -> bool:
        return await standing() == ("71.1.0", "71.2.0", "rolled_back")

    def ran() -> list[str]:
        """The versions that started on the machine, in order."""
        return [line["extra"]["version"] for line in pc.said() if line["msg"] == "started"]

    try:
        with serving(downloads) as address, relay(cluster, s3_container, tmp_path) as port:
            pc = Machine(
                tmp_path, port, tmp_path / "bridge-ca.pem", program=agent("71.0.0"), downloads=address
            )
            pc.leave_code(await office.pairing_code())
            with pc.on():
                await until("the release that does not run is taken back", went_back, within=120)
                online = await until("the machine is online", office.machine)
                assert online["version"] == "71.1.0"
            # switched off and on, it starts with the release, not with what the installer brought
            before = len(ran())
            with pc.on():

                async def started() -> bool:
                    return len(ran()) > before

                await until("the release runs again", started)
    finally:
        for hour in HOURS:
            await control.state.config.reset(hour, actor=actor)
        for version in ("71.1.0", "71.2.0"):
            await control.client.patch(f"{RELEASES}/{version}", json={"status": "withdrawn"}, headers=staff)

    assert ran()[0] == "71.0.0" and set(ran()[1:]) == {"71.1.0"}, ran()
    listed = (await control.client.get(RELEASES, headers=staff)).json()["releases"]
    fleet = {one["version"]: (one["running"], one["standing"]) for one in listed}
    assert fleet["71.1.0"] == (1, {}) and fleet["71.2.0"] == (0, {"rolled_back": 1})

    sweep = bridge.BridgeActivities(control.state.db, control.state.config, MemoryPublisher(), MemoryMailer())
    await sweep.sweep()
    async with control.state.db.platform_tx() as s:
        events = await s.scalars(
            select(AuditEvent)
            .where(AuditEvent.org_id == uuid.UUID(office.org["id"]), AuditEvent.target_type == "bridge_agent")
            .order_by(AuditEvent.id)
        )
        said = [(e.action, {k: v for k, v in e.details.items() if k != "at"}) for e in events]
    assert said[0][0] == "bridge.agent_paired"
    assert said[1:] == [
        ("bridge.agent_updated", {"from": "71.0.0", "to": "71.1.0"}),
        ("bridge.update_rolled_back", {"version": "71.2.0"}),
    ]

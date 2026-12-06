"""SFTP drop end to end (P1-T9b): an SSH client → the SFTP gateway → control-api (real Control DB) → staging in the
object store, and the ingest workflow started."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from typing import Any

import asyncssh
import pytest

from control_api.models import Upload
from control_api.testing import SFTP_HOOK_SECRET
from sftp_gateway.control import ControlClient
from sftp_gateway.server import Gateway, listen
from sftp_gateway.store import Staging

pytestmark = pytest.mark.integration
MIB = 1024 * 1024


@pytest.fixture
async def gateway(control: Any, s3_client: Any) -> AsyncIterator[int]:
    """The gateway on a free port, talking to the control harness app and the test bucket. 5 MiB parts (S3's
    smallest) so a 12 MiB file goes through a real multipart upload."""
    client = ControlClient("http://control.test", SFTP_HOOK_SECRET, client=control.client)
    gw = Gateway(client, Staging(s3_client, control.settings.s3_bucket), part_bytes=5 * MIB)
    server = await listen(gw, "127.0.0.1", 0, [asyncssh.generate_private_key("ssh-ed25519")])
    try:
        yield server.sockets[0].getsockname()[1]
    finally:
        server.close()
        await server.wait_closed()


async def tenant(control: Any) -> tuple[dict[str, str], str, asyncssh.SSHKey, str]:
    """An org with one registered key: (headers, slug, private key, key ID)."""
    token, org = await control.signup("Sftp Drop Traders", "IN")
    headers = control.auth(token, org["id"])
    key = asyncssh.generate_private_key("ssh-ed25519")
    line = key.export_public_key().decode().strip()
    r = await control.client.post(
        "/v1/sftp/keys", json={"name": "Server", "public_key": line}, headers=headers
    )
    assert r.status_code == 201, r.text
    return headers, org["slug"], key, r.json()["id"]


def connect(port: int, username: str, key: asyncssh.SSHKey) -> Any:
    return asyncssh.connect(
        "127.0.0.1",
        port,
        username=username,
        client_keys=[key],
        known_hosts=None,
        agent_path=None,
        config=None,
    )


async def sftp_uploads(control: Any, headers: dict[str, str]) -> list[dict[str, Any]]:
    items = (await control.client.get("/v1/uploads", headers=headers)).json()["items"]
    return [u for u in items if u["channel"] == "sftp"]


async def staged(control: Any, s3_client: Any, upload_id: str) -> bytes:
    async with control.state.db.platform_tx() as s:
        row = await s.get(Upload, uuid.UUID(upload_id))
    assert row is not None and row.staging_key is not None
    body: bytes = s3_client.get_object(Bucket=control.settings.s3_bucket, Key=row.staging_key)["Body"].read()
    return body


async def test_files_dropped_over_sftp_land_in_staging_and_ingest_starts(
    control: Any, s3_client: Any, gateway: int
) -> None:
    headers, slug, key, _key_id = await tenant(control)
    small = b"item,amount\nrent,1200.00\n"
    large = bytes(range(256)) * (12 * MIB // 256)
    started = len(control.state.workflows.started)
    async with connect(gateway, slug, key) as conn, conn.start_sftp_client() as sftp:
        async with sftp.open("march.csv", "wb") as f:
            await f.write(small)
        async with sftp.open("ledger.bin", "wb") as f:  # several writes in flight, three 5 MiB parts
            await f.write(large)
        async with sftp.open("april.csv.filepart", "wb") as f:  # WinSCP's temporary name, then its rename
            await f.write(b"a,b\n1,2\n")
        await sftp.rename("april.csv.filepart", "april.csv")
    uploads = {u["filename"]: u for u in await sftp_uploads(control, headers)}
    assert set(uploads) == {"march.csv", "ledger.bin", "april.csv"}
    assert {u["status"] for u in uploads.values()} == {"uploaded"}
    assert uploads["ledger.bin"]["size"] == len(large)
    assert await staged(control, s3_client, uploads["march.csv"]["id"]) == small
    assert await staged(control, s3_client, uploads["ledger.bin"]["id"]) == large
    assert len(control.state.workflows.started) - started == 3


async def test_a_revoked_key_cannot_log_in(control: Any, gateway: int) -> None:
    headers, slug, key, key_id = await tenant(control)
    async with connect(gateway, slug, key):
        pass
    assert (await control.client.delete(f"/v1/sftp/keys/{key_id}", headers=headers)).status_code == 204
    with pytest.raises(asyncssh.PermissionDenied):
        async with connect(gateway, slug, key):
            pass


async def test_a_dropped_connection_leaves_nothing_to_ingest(
    control: Any, s3_client: Any, gateway: int
) -> None:
    headers, slug, key, _key_id = await tenant(control)
    started = len(control.state.workflows.started)
    conn = await connect(gateway, slug, key)
    sftp = await conn.start_sftp_client()
    f = await sftp.open("half.csv", "wb")
    await f.write(b"x" * (6 * MIB))  # one part already sent
    conn.abort()
    for _ in range(100):
        uploads = await sftp_uploads(control, headers)
        if uploads and uploads[0]["status"] != "uploading":
            break
        await asyncio.sleep(0.1)
    [up] = uploads
    assert up["status"] == "failed" and up["error"] == {"code": "transfer-interrupted"}
    assert len(control.state.workflows.started) == started
    parts = s3_client.list_multipart_uploads(Bucket=control.settings.s3_bucket, Prefix="staging/sftp/")
    assert not parts.get("Uploads")  # the unfinished multipart upload was aborted

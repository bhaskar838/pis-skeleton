"""E-mail-in end to end (P1-T9a): an SMTP client → the mail-in receiver → control-api (real Control DB) → staging in
the object store, ready for the ingest workflow."""

from __future__ import annotations

import asyncio
import email.policy
import smtplib
import uuid
from collections.abc import AsyncIterator
from email.message import EmailMessage
from typing import Any

import pytest
from sqlalchemy import select

from control_api.models import InboundAddress, Upload
from control_api.testing import MAIL_HOOK_SECRET
from mail_in.__main__ import serve
from mail_in.control import ControlClient
from mail_in.settings import MailInSettings
from mail_in.smtp import Handler, smtp_factory
from mail_in.store import Staging

pytestmark = pytest.mark.integration


@pytest.fixture
async def receiver(control: Any, s3_client: Any) -> AsyncIterator[int]:
    """The SMTP receiver on a free port, talking to the control harness app and the test bucket."""
    client = ControlClient("http://control.test", MAIL_HOOK_SECRET, client=control.client)
    handler = Handler(client, Staging(s3_client, control.settings.s3_bucket))
    server = await asyncio.get_running_loop().create_server(
        smtp_factory(handler, hostname="mail-in.test", max_bytes=40 * 1024 * 1024), "127.0.0.1", 0
    )
    async with server:
        yield server.sockets[0].getsockname()[1]


def invoice(sender: str, to: str) -> bytes:
    msg = EmailMessage()
    msg["From"] = f"Asha <{sender}>"
    msg["To"] = to
    msg["Subject"] = "March invoice"
    msg.set_content("Attached.")
    msg.add_attachment(b"item,amount\nrent,1200.00\n", maintype="text", subtype="csv", filename="march.csv")
    return msg.as_bytes(policy=email.policy.SMTP)


def send(port: int, raw: bytes, to: list[str]) -> dict[str, Any]:
    with smtplib.SMTP("127.0.0.1", port, timeout=30) as smtp:
        refused: dict[str, Any] = smtp.sendmail("bounce@vendor.example", to, raw)
        return refused


async def org_with_address(control: Any) -> tuple[dict[str, str], str, str]:
    token, org = await control.signup("Mail In Traders", "IN")
    headers = control.auth(token, org["id"])
    address = (await control.client.post("/v1/inbound-address", headers=headers)).json()["address"]
    me = (await control.client.get("/v1/me", headers=control.auth(token))).json()
    return headers, address, me["user"]["email"]


async def test_a_mailed_invoice_lands_in_staging_and_ingest_starts(
    control: Any, s3_client: Any, receiver: int
) -> None:
    headers, address, owner = await org_with_address(control)
    raw = invoice(owner, address)
    started = len(control.state.workflows.started)
    assert await asyncio.to_thread(send, receiver, raw, [address]) == {}

    uploads = (await control.client.get("/v1/uploads", headers=headers)).json()["items"]
    [up] = [u for u in uploads if u["channel"] == "email"]
    assert up["filename"] == "March invoice.eml" and up["status"] == "uploaded" and up["size"] == len(raw)
    assert up["content_type"] == "message/rfc822"
    async with control.state.db.platform_tx() as s:
        row = await s.get(Upload, uuid.UUID(up["id"]))
    assert row is not None and row.staging_key is not None
    stored = s3_client.get_object(Bucket=control.settings.s3_bucket, Key=row.staging_key)["Body"].read()
    assert stored == raw  # the message exactly as received; the ingest workflow takes it from here
    assert [w[1].upload_id for w in control.state.workflows.started[started:]] == [up["id"]]


async def test_a_retried_transaction_finds_the_first_upload(control: Any, receiver: int) -> None:
    """A sending server that did not see our 250 sends the same bytes again: answered 250, nothing stored twice."""
    headers, address, owner = await org_with_address(control)
    raw = invoice(owner, address)
    started = len(control.state.workflows.started)
    assert await asyncio.to_thread(send, receiver, raw, [address]) == {}
    assert await asyncio.to_thread(send, receiver, raw, [address]) == {}
    uploads = (await control.client.get("/v1/uploads", headers=headers)).json()["items"]
    assert len([u for u in uploads if u["channel"] == "email"]) == 1
    assert len(control.state.workflows.started) == started + 1


async def test_strangers_and_unknown_addresses_are_refused_at_smtp(control: Any, receiver: int) -> None:
    headers, address, _ = await org_with_address(control)
    with pytest.raises(smtplib.SMTPDataError) as err:
        await asyncio.to_thread(send, receiver, invoice("someone@stranger.example", address), [address])
    assert err.value.smtp_code == 550 and b"sender-not-allowed" in err.value.smtp_error
    with pytest.raises(smtplib.SMTPDataError) as err:
        await asyncio.to_thread(
            send, receiver, invoice("a@b.example", "x"), ["nobody.aaaaaaaaaaaa@in.dcs.local"]
        )
    assert err.value.smtp_code == 550 and b"5.1.1" in err.value.smtp_error
    a = (await control.client.get("/v1/inbound-address", headers=headers)).json()
    assert a["refused_count"] == 1 and a["last_refused_reason"] == "sender-not-allowed"
    async with control.state.db.platform_tx() as s:
        rows = await s.execute(select(Upload).where(Upload.source_id == uuid.UUID(a["source_id"])))
    assert rows.scalars().all() == []  # a refused message is not stored
    async with control.state.db.platform_tx() as s:
        assert (
            await s.execute(
                select(InboundAddress.refused_count).where(InboundAddress.id == uuid.UUID(a["id"]))
            )
        ).scalar_one() == 1


async def test_the_service_refuses_to_start_without_its_key_or_queue() -> None:
    with pytest.raises(SystemExit, match="DCS_MAIL_HOOK_SECRET"):
        await serve(MailInSettings(mail_hook_secret=""))
    with pytest.raises(SystemExit, match="DCS_MAIL_IN_SQS_QUEUE_URL"):
        await serve(MailInSettings(mail_hook_secret="k", mail_in_mode="ses", mail_in_sqs_queue_url=""))


async def test_the_service_serves_smtp_from_its_settings(control: Any, s3_container: dict[str, str]) -> None:
    """``serve`` wires the receiver from settings alone (here: an unreachable control-api, so it defers)."""
    import socket

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    settings = MailInSettings(
        mail_hook_secret="k",
        mail_in_port=port,
        control_api_url="http://127.0.0.1:9",
        control_timeout_s=2,
        s3_endpoint=s3_container["endpoint"],
        s3_access_key=s3_container["access_key"],
        s3_secret_key=s3_container["secret_key"],
        s3_bucket=control.settings.s3_bucket,
    )
    task = asyncio.create_task(serve(settings))
    try:
        for _ in range(50):
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=1):
                    break
            except OSError:
                await asyncio.sleep(0.1)
        with pytest.raises(smtplib.SMTPDataError) as err:
            await asyncio.to_thread(send, port, invoice("a@b.example", "x"), ["x.yyyyyyyyyyyy@in.dcs.local"])
        assert err.value.smtp_code == 451
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

"""Mail adapter (P1-T9a, ADR-0036) without Docker: headers, delivery, the SMTP receiver, the SES poller (moto)."""

from __future__ import annotations

import asyncio
import email.policy
import hashlib
import json
import smtplib
import uuid
from collections.abc import AsyncIterator, Iterator
from email.message import EmailMessage
from typing import Any

import boto3
import pytest
from moto import mock_aws

from mail_in.control import (
    Accepted,
    Answer,
    ControlClient,
    ControlRejectedError,
    ControlUnavailableError,
    Offer,
    Refused,
)
from mail_in.delivery import deliver
from mail_in.headers import MAX_HEADER_BYTES, header_block, summarize
from mail_in.ses import SesPoller, parse_notification
from mail_in.smtp import MAX_RECIPIENTS, Handler, smtp_factory
from mail_in.store import MessageGoneError, Staging, StoreUnavailableError

DOMAIN = "in.dcs.test"
GOOD = f"acme.abcdefghijkl@{DOMAIN}"


# ------------------------------------------------------------------------------------------- fakes
class FakeControl:
    """control-api's decisions, scripted: every recipient at GOOD is accepted, the rest unknown."""

    def __init__(
        self, *, status: str = "uploading", refuse: str | None = None, fail: Exception | None = None
    ):
        self.status = status
        self.refuse = refuse
        self.fail = fail
        self.offers: list[Offer] = []
        self.reported: list[tuple[str, list[tuple[uuid.UUID, int]]]] = []

    async def accept(self, offer: Offer) -> Answer:
        if self.fail is not None:
            raise self.fail
        self.offers.append(offer)
        accepted, refused = [], []
        for rcpt in offer.recipients:
            if rcpt.lower() == GOOD and self.refuse is None:
                upload = uuid.uuid5(uuid.NAMESPACE_URL, offer.message_id + rcpt)
                accepted.append(Accepted(rcpt, upload, f"staging/mail/{upload}-x", self.status))
            else:
                refused.append(Refused(rcpt, self.refuse if rcpt.lower() == GOOD else "unknown-recipient"))
        return Answer(tuple(accepted), tuple(refused))

    async def received(self, message_id: str, uploads: list[tuple[uuid.UUID, int]]) -> int:
        self.reported.append((message_id, uploads))
        return len(uploads)


class FakeStaging:
    def __init__(self, fail: Exception | None = None) -> None:
        self.objects: dict[str, bytes] = {}
        self.fail = fail

    async def put(self, key: str, data: bytes) -> None:
        if self.fail is not None:
            raise self.fail
        self.objects[key] = data


def message(
    *, sender: str = "Asha <asha@vendor.example>", subject: str = "Invoice March", attach: bool = True
) -> bytes:
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = GOOD
    msg["Subject"] = subject
    msg.set_content("See attached.")
    if attach:
        msg.add_attachment(b"id,amount\n1,10.50\n", maintype="text", subtype="csv", filename="march.csv")
    return msg.as_bytes(policy=email.policy.SMTP)  # CRLF line endings, as on the wire


# ----------------------------------------------------------------------------------------- headers
def test_the_summary_holds_the_from_mailboxes_and_the_decoded_subject() -> None:
    raw = (
        b"From: =?utf-8?q?Asha_R=C3=A3o?= <Asha@Vendor.example>\r\n"
        b"Subject: =?utf-8?b?4KSs4KS/4KSyIOCkruCkvuCksOCljeCkmg==?=\r\n"
        b"  (March)\r\n"
        b"\r\n"
        b"From: someone@else.example\r\n"
    )
    summary = summarize(raw)
    assert summary.from_ == ("Asha@Vendor.example",)  # case kept: control-api normalises
    assert summary.subject == "बिल मार्च (March)"


def test_from_values_that_are_not_mailboxes_give_none() -> None:
    assert summarize(b"From: not an address\r\nSubject:   \r\n\r\nbody").from_ == ()
    assert summarize(b"From: a@x.example, b@y.example\r\n\r\n").from_ == ("a@x.example", "b@y.example")
    assert summarize(b"Subject: hi\r\n\r\n") == summarize(b"Subject: hi\r\n\r\n")
    assert summarize(b"Subject:   \r\n\r\n").subject is None


def test_only_the_header_block_is_read() -> None:
    raw = b"Subject: a\r\n\r\n" + b"X" * 10
    assert header_block(raw) == b"Subject: a\r\n\r\n"
    huge = b"X-Pad: " + b"y" * (MAX_HEADER_BYTES * 2)
    assert len(header_block(huge)) == MAX_HEADER_BYTES


def test_an_undecodable_subject_is_kept_as_written() -> None:
    assert summarize(b"Subject: =?x-unknown?q?abc?=\r\n\r\n").subject == "=?x-unknown?q?abc?="


# ---------------------------------------------------------------------------------------- delivery
def offer(*recipients: str, message_id: str = "m-1") -> Offer:
    return Offer(message_id, 100, "bounce@vendor.example", ("asha@vendor.example",), "Invoice", recipients)


async def test_accepted_recipients_get_the_message_and_are_reported() -> None:
    control, written = FakeControl(), []

    async def write(key: str) -> None:
        written.append(key)

    outcome = await deliver(offer(GOOD, "x@other.example"), write, control)  # type: ignore[arg-type]
    assert len(written) == 1 and written[0].startswith("staging/mail/")
    assert outcome.started == 1 and [r.reason for r in outcome.refused] == ["unknown-recipient"]
    assert control.reported == [("m-1", [(outcome.accepted[0].upload_id, 100)])]


async def test_a_redelivered_message_already_received_is_neither_written_nor_reported() -> None:
    control, written = FakeControl(status="uploaded"), []

    async def write(key: str) -> None:
        written.append(key)

    outcome = await deliver(offer(GOOD), write, control)  # type: ignore[arg-type]
    assert outcome.accepted and written == [] and control.reported == [] and outcome.started == 0
    assert not outcome.only_unknown_recipients


async def test_a_refused_message_writes_nothing() -> None:
    control = FakeControl(refuse="sender-not-allowed")

    async def write(key: str) -> None:
        raise AssertionError("nothing may be written")

    outcome = await deliver(offer(GOOD), write, control)  # type: ignore[arg-type]
    assert outcome.refused[0].reason == "sender-not-allowed" and not outcome.only_unknown_recipients


# -------------------------------------------------------------------------------------------- smtp
@pytest.fixture
async def smtp() -> AsyncIterator[Any]:
    """An SMTP receiver on a free local port, wired to fakes the test can change."""

    class Box:
        control = FakeControl()
        staging = FakeStaging()
        port = 0

    box = Box()

    class Proxy:
        async def accept(self, o: Offer) -> Answer:
            return await box.control.accept(o)

        async def received(self, m: str, u: list[tuple[uuid.UUID, int]]) -> int:
            return await box.control.received(m, u)

    class StagingProxy:
        async def put(self, key: str, data: bytes) -> None:
            await box.staging.put(key, data)

    handler = Handler(Proxy(), StagingProxy())  # type: ignore[arg-type]
    server = await asyncio.get_running_loop().create_server(
        smtp_factory(handler, hostname="mail-in.test", max_bytes=64 * 1024), "127.0.0.1", 0
    )
    box.port = server.sockets[0].getsockname()[1]
    async with server:
        yield box
    server.close()


def send(
    port: int, raw: bytes, recipients: list[str], sender: str = "bounce@vendor.example"
) -> dict[str, Any]:
    with smtplib.SMTP("127.0.0.1", port, timeout=10) as client:
        refused: dict[str, Any] = client.sendmail(sender, recipients, raw)
        return refused


async def test_an_accepted_message_is_stored_once_per_upload_and_answered_250(smtp: Any) -> None:
    raw = message()
    refused = await asyncio.to_thread(send, smtp.port, raw, [GOOD.upper()])
    assert refused == {}
    [(key, body)] = smtp.staging.objects.items()
    assert key.startswith("staging/mail/") and body == raw  # byte for byte
    [sent] = smtp.control.offers
    assert sent.from_ == ("asha@vendor.example",) and sent.subject == "Invoice March"
    assert sent.mail_from == "bounce@vendor.example" and sent.recipients == (GOOD.upper(),)
    assert sent.size == len(body) and sent.auth is None
    assert (
        sent.message_id == hashlib.sha256(raw).hexdigest()
    )  # a retry of the same bytes finds the same upload


async def test_mail_for_no_address_of_ours_is_refused_550_511(smtp: Any) -> None:
    with pytest.raises(smtplib.SMTPDataError) as err:
        await asyncio.to_thread(send, smtp.port, message(), ["someone@elsewhere.example"])
    assert err.value.smtp_code == 550 and b"5.1.1" in err.value.smtp_error
    assert smtp.staging.objects == {}


async def test_a_refusal_names_its_reason(smtp: Any) -> None:
    smtp.control = FakeControl(refuse="sender-not-allowed")
    with pytest.raises(smtplib.SMTPDataError) as err:
        await asyncio.to_thread(send, smtp.port, message(), [GOOD])
    assert err.value.smtp_code == 550 and b"5.7.1" in err.value.smtp_error
    assert b"sender-not-allowed" in err.value.smtp_error


@pytest.mark.parametrize(
    "failure",
    [ControlUnavailableError("down"), ControlRejectedError("HTTP 404")],
    ids=["control-down", "wrong-key"],
)
async def test_control_api_trouble_defers_the_message_451(smtp: Any, failure: Exception) -> None:
    smtp.control = FakeControl(fail=failure)
    with pytest.raises(smtplib.SMTPDataError) as err:
        await asyncio.to_thread(send, smtp.port, message(), [GOOD])
    assert err.value.smtp_code == 451


async def test_store_trouble_defers_the_message_451(smtp: Any) -> None:
    smtp.staging = FakeStaging(fail=StoreUnavailableError("put_object"))
    with pytest.raises(smtplib.SMTPDataError) as err:
        await asyncio.to_thread(send, smtp.port, message(), [GOOD])
    assert err.value.smtp_code == 451


async def test_messages_over_the_receivers_cap_are_refused_by_smtp_itself(smtp: Any) -> None:
    big = message(attach=False) + b"\r\n" + b"A" * (70 * 1024)
    with pytest.raises((smtplib.SMTPDataError, smtplib.SMTPSenderRefused)) as err:
        await asyncio.to_thread(send, smtp.port, big, [GOOD])
    assert err.value.smtp_code == 552
    assert smtp.control.offers == []


async def test_at_most_100_recipients_per_message(smtp: Any) -> None:
    rcpts = [GOOD] + [f"r{i}@elsewhere.example" for i in range(MAX_RECIPIENTS)]
    refused = await asyncio.to_thread(send, smtp.port, message(), rcpts)
    assert list(refused) == [rcpts[-1]] and refused[rcpts[-1]][0] == 452
    assert len(smtp.control.offers[0].recipients) == MAX_RECIPIENTS


# --------------------------------------------------------------------------------------------- ses
def notification(
    *, bucket: str = "ses-in", key: str = "inbound/abc", message_id: str = "ses-1"
) -> dict[str, Any]:
    """An SES ``Received`` notification with an S3 action, as SES publishes it (trimmed to what is read)."""
    return {
        "notificationType": "Received",
        "mail": {
            "timestamp": "2026-12-06T10:00:00.000Z",
            "source": "bounce@vendor.example",
            "messageId": message_id,
            "destination": [GOOD],
            "commonHeaders": {
                "from": ["Asha <asha@vendor.example>"],
                "to": [GOOD],
                "subject": "Invoice March",
            },
        },
        "receipt": {
            "recipients": [GOOD],
            "spfVerdict": {"status": "PASS"},
            "dkimVerdict": {"status": "PASS"},
            "dmarcVerdict": {"status": "GRAY"},
            "virusVerdict": {"status": "PASS"},
            "spamVerdict": {"status": "PASS"},
            "action": {"type": "S3", "bucketName": bucket, "objectKey": key},
        },
    }


def test_ses_notifications_are_read_raw_or_wrapped_by_sns() -> None:
    raw = notification()
    wrapped = {"Type": "Notification", "MessageId": "sns-1", "Message": json.dumps(raw)}
    for body in (json.dumps(raw), json.dumps(wrapped)):
        msg = parse_notification(body)
        assert msg is not None
        assert (msg.message_id, msg.bucket, msg.key) == ("ses-1", "ses-in", "inbound/abc")
        assert msg.from_ == ("asha@vendor.example",) and msg.recipients == (GOOD,)
        assert msg.mail_from == "bounce@vendor.example" and msg.subject == "Invoice March"
        assert msg.auth == {"spf": "PASS", "dkim": "PASS", "dmarc": "GRAY", "virus": "PASS"}


def test_other_ses_notifications_are_ignored_and_broken_ones_raise() -> None:
    assert parse_notification(json.dumps({"notificationType": "Bounce"})) is None
    sns_action = notification()
    sns_action["receipt"]["action"] = {"type": "SNS", "topicArn": "arn:aws:sns:x"}
    assert parse_notification(json.dumps(sns_action)) is None
    no_verdicts = notification()
    del no_verdicts["receipt"]["spfVerdict"]
    assert parse_notification(json.dumps(no_verdicts)).auth["spf"] is None  # type: ignore[union-attr]
    with pytest.raises(ValueError):
        parse_notification("not json")
    with pytest.raises(KeyError):
        parse_notification(json.dumps({"notificationType": "Received", "mail": {}}))


@pytest.fixture
def aws() -> Iterator[dict[str, Any]]:
    with mock_aws():
        s3 = boto3.client("s3", region_name="us-east-1")
        sqs = boto3.client("sqs", region_name="us-east-1")
        s3.create_bucket(Bucket="ses-in")
        s3.create_bucket(Bucket="platform")
        queue = sqs.create_queue(QueueName="mail-in")["QueueUrl"]
        yield {"s3": s3, "sqs": sqs, "queue": queue}


def poller(aws: dict[str, Any], control: Any) -> SesPoller:
    return SesPoller(
        aws["sqs"], aws["queue"], Staging(aws["s3"], "platform"), control, wait_s=0, visibility_s=30
    )


def waiting(aws: dict[str, Any]) -> int:
    attrs = aws["sqs"].get_queue_attributes(
        QueueUrl=aws["queue"],
        AttributeNames=["ApproximateNumberOfMessages", "ApproximateNumberOfMessagesNotVisible"],
    )["Attributes"]
    return int(attrs["ApproximateNumberOfMessages"]) + int(attrs["ApproximateNumberOfMessagesNotVisible"])


async def test_the_ses_poller_copies_the_message_to_staging_then_cleans_up(aws: dict[str, Any]) -> None:
    raw = message()
    aws["s3"].put_object(Bucket="ses-in", Key="inbound/abc", Body=raw)
    aws["sqs"].send_message(QueueUrl=aws["queue"], MessageBody=json.dumps(notification()))
    control = FakeControl()
    assert await poller(aws, control).poll_once() == 1
    [sent] = control.offers
    assert sent.message_id == "ses-1" and sent.size == len(raw) and sent.auth["dmarc"] == "GRAY"  # type: ignore[index]
    key = control.reported[0][1][0][0]
    stored = aws["s3"].list_objects_v2(Bucket="platform")["Contents"]
    assert [o["Key"] for o in stored] == [f"staging/mail/{key}-x"]
    copy = aws["s3"].get_object(Bucket="platform", Key=stored[0]["Key"])
    assert copy["Body"].read() == raw and copy["ContentType"] == "message/rfc822"
    assert "Contents" not in aws["s3"].list_objects_v2(Bucket="ses-in")  # SES's copy deleted
    assert waiting(aws) == 0


async def test_a_notification_whose_message_is_gone_is_finished(aws: dict[str, Any]) -> None:
    aws["sqs"].send_message(QueueUrl=aws["queue"], MessageBody=json.dumps(notification()))
    control = FakeControl()
    assert await poller(aws, control).poll_once() == 1
    assert control.offers == [] and waiting(aws) == 0


async def test_unreadable_and_foreign_notifications_are_dropped(aws: dict[str, Any]) -> None:
    aws["sqs"].send_message(QueueUrl=aws["queue"], MessageBody="garbage")
    aws["sqs"].send_message(QueueUrl=aws["queue"], MessageBody=json.dumps({"notificationType": "Delivery"}))
    assert await poller(aws, FakeControl()).poll_once() == 2
    assert waiting(aws) == 0


@pytest.mark.parametrize("failure", [ControlUnavailableError("down"), ControlRejectedError("HTTP 400")])
async def test_a_failed_delivery_stays_in_the_queue_with_ses_copy_kept(
    aws: dict[str, Any], failure: Exception
) -> None:
    aws["s3"].put_object(Bucket="ses-in", Key="inbound/abc", Body=message())
    aws["sqs"].send_message(QueueUrl=aws["queue"], MessageBody=json.dumps(notification()))
    assert await poller(aws, FakeControl(fail=failure)).poll_once() == 0
    assert waiting(aws) == 1
    assert len(aws["s3"].list_objects_v2(Bucket="ses-in")["Contents"]) == 1


async def test_store_failures_are_told_apart() -> None:
    from botocore.exceptions import ClientError, EndpointConnectionError

    class S3:
        def __init__(self, exc: Exception) -> None:
            self.exc = exc

        def head_object(self, **_: Any) -> Any:
            raise self.exc

    gone = ClientError({"Error": {"Code": "404"}}, "HeadObject")
    denied = ClientError({"Error": {"Code": "AccessDenied"}}, "HeadObject")
    with pytest.raises(MessageGoneError):
        await Staging(S3(gone), "b").size("b", "k")
    with pytest.raises(StoreUnavailableError):
        await Staging(S3(denied), "b").size("b", "k")
    with pytest.raises(StoreUnavailableError):
        await Staging(S3(EndpointConnectionError(endpoint_url="http://x")), "b").size("b", "k")


async def test_the_control_client_maps_answers_to_errors() -> None:
    import httpx

    def app(request: httpx.Request) -> httpx.Response:
        if request.headers.get("X-DCS-Hook-Key") != "k":
            return httpx.Response(404)
        path = request.url.path
        if path.endswith("/accept"):
            body = json.loads(request.content)
            if body["message_id"] == "boom":
                return httpx.Response(503)
            return httpx.Response(
                200,
                json={
                    "accepted": [
                        {
                            "recipient": GOOD,
                            "upload_id": str(uuid.UUID(int=1)),
                            "staging_key": "s/k",
                            "status": "uploading",
                        }
                    ],
                    "refused": [{"recipient": "x@y.example", "reason": "unknown-recipient"}],
                },
            )
        return httpx.Response(200, json={"started": 1})

    client = ControlClient(
        "http://control.test",
        "k",
        client=httpx.AsyncClient(transport=httpx.MockTransport(app), base_url="http://control.test"),
    )
    answer = await client.accept(offer(GOOD, "x@y.example"))
    assert (
        answer.accepted[0].upload_id == uuid.UUID(int=1) and answer.refused[0].reason == "unknown-recipient"
    )
    assert await client.received("m-1", [(uuid.UUID(int=1), 100)]) == 1
    with pytest.raises(ControlUnavailableError):
        await client.accept(offer(GOOD, message_id="boom"))
    wrong = ControlClient(
        "http://control.test",
        "nope",
        client=httpx.AsyncClient(transport=httpx.MockTransport(app), base_url="http://control.test"),
    )
    with pytest.raises(ControlRejectedError):
        await wrong.accept(offer(GOOD))
    await client.aclose()

    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    offline = ControlClient(
        "http://control.test",
        "k",
        client=httpx.AsyncClient(transport=httpx.MockTransport(down), base_url="http://control.test"),
    )
    with pytest.raises(ControlUnavailableError):
        await offline.received("m-1", [(uuid.UUID(int=1), 1)])

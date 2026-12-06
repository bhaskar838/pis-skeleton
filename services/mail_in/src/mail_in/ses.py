"""The production receiver: Amazon SES receipt notifications from SQS.

An SES receipt rule (P9, infrastructure as code) stores each message in an S3 bucket and publishes a
``Received`` notification, through SNS or directly, to an SQS queue. For each notification the poller asks
control-api, copies SES's object to each accepted upload's staging key (a server-side copy), reports it, then
deletes SES's object and the SQS message. The receiver's verdicts (SPF, DKIM, DMARC, virus) go to control-api,
which decides whether the sender is verified.

SQS delivers at least once. A notification whose processing fails stays in the queue and comes back after the
visibility timeout; SES's message ID finds the same uploads, so nothing is stored twice. A notification that cannot
be read, or whose object is already gone (an earlier attempt finished), is deleted.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from mail_in.control import ControlClient, ControlRejectedError, ControlUnavailableError, Offer
from mail_in.delivery import deliver
from mail_in.headers import mailboxes
from mail_in.store import MessageGoneError, Staging, StoreUnavailableError

log = logging.getLogger(__name__)

VERDICTS = {"spf": "spfVerdict", "dkim": "dkimVerdict", "dmarc": "dmarcVerdict", "virus": "virusVerdict"}


@dataclass(frozen=True)
class SesMessage:
    message_id: str
    bucket: str
    key: str
    mail_from: str | None
    from_: tuple[str, ...]
    subject: str | None
    recipients: tuple[str, ...]
    auth: dict[str, str | None]


def _verdict(receipt: dict[str, Any], field: str) -> str | None:
    value = receipt.get(field)
    status = value.get("status") if isinstance(value, dict) else None
    return status if isinstance(status, str) else None


def parse_notification(body: str) -> SesMessage | None:
    """The message an SES ``Received`` notification describes (raw or wrapped by SNS); None for other kinds.

    Raises ``ValueError`` / ``KeyError`` / ``TypeError`` when the body is not a well-formed notification."""
    data = json.loads(body)
    if data.get("Type") == "Notification" and isinstance(data.get("Message"), str):
        data = json.loads(data["Message"])
    if data.get("notificationType") != "Received":
        return None
    mail, receipt = data["mail"], data["receipt"]
    action = receipt["action"]
    if action.get("type") != "S3":
        return None
    headers = mail.get("commonHeaders") or {}
    subject = headers.get("subject")
    return SesMessage(
        message_id=str(mail["messageId"]),
        bucket=str(action["bucketName"]),
        key=str(action["objectKey"]),
        mail_from=mail.get("source") or None,
        from_=mailboxes([str(v) for v in headers.get("from") or []]),
        subject=subject if isinstance(subject, str) else None,
        recipients=tuple(str(r) for r in receipt["recipients"]),
        auth={name: _verdict(receipt, field) for name, field in VERDICTS.items()},
    )


def sqs_client(region: str) -> Any:
    import boto3

    return boto3.client("sqs", region_name=region)


class SesPoller:
    def __init__(
        self,
        sqs: Any,
        queue_url: str,
        staging: Staging,
        control: ControlClient,
        *,
        wait_s: int = 20,
        visibility_s: int = 300,
    ) -> None:
        self.sqs = sqs
        self.queue_url = queue_url
        self.staging = staging
        self.control = control
        self.wait_s = wait_s
        self.visibility_s = visibility_s

    async def _sqs(self, method: str, **kwargs: Any) -> Any:
        return await asyncio.to_thread(getattr(self.sqs, method), QueueUrl=self.queue_url, **kwargs)

    async def poll_once(self) -> int:
        """Receive up to 10 notifications and handle each; returns how many were finished (deleted)."""
        try:
            resp = await self._sqs(
                "receive_message",
                MaxNumberOfMessages=10,
                WaitTimeSeconds=self.wait_s,
                VisibilityTimeout=self.visibility_s,
            )
        except (BotoCoreError, ClientError) as exc:
            log.warning("SQS receive failed", extra={"cause": type(exc).__name__})
            return 0
        done = 0
        for item in resp.get("Messages", []):
            if await self.handle(item["Body"]):
                await self._sqs("delete_message", ReceiptHandle=item["ReceiptHandle"])
                done += 1
        return done

    async def handle(self, body: str) -> bool:
        """True when the notification is finished with (delete it), False to have it delivered again later."""
        try:
            msg = parse_notification(body)
        except (ValueError, KeyError, TypeError):
            log.warning("unreadable SES notification dropped")
            return True
        if msg is None:
            return True
        try:
            size = await self.staging.size(msg.bucket, msg.key)
        except MessageGoneError:
            return True  # an earlier attempt delivered it and deleted SES's copy
        except StoreUnavailableError:
            return False
        offer = Offer(
            message_id=msg.message_id,
            size=size,
            mail_from=msg.mail_from,
            from_=msg.from_,
            subject=msg.subject,
            recipients=msg.recipients,
            auth=msg.auth,
        )

        async def write(key: str) -> None:
            await self.staging.copy(key, msg.bucket, msg.key)

        try:
            await deliver(offer, write, self.control)
            await self.staging.delete(msg.bucket, msg.key)
        except (ControlUnavailableError, StoreUnavailableError, MessageGoneError) as exc:
            log.warning("SES message deferred", extra={"cause": type(exc).__name__})
            return False
        except ControlRejectedError:
            log.error("control-api refused the mail adapter's request")
            return False
        return True

    async def run(self) -> None:
        while True:
            await self.poll_once()

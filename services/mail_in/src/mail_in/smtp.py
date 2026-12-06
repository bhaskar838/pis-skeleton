"""The dev and CI receiver: an SMTP server (aiosmtpd) that stores nothing it was not told to.

It never relays: a message goes to control-api's ``accept`` and, for each accepted recipient, to a staging key.
SMTP replies follow the outcome so the sending server knows what happened:

* at least one recipient accepted: ``250``;
* none of the recipients is one of our addresses: ``550 5.1.1``;
* refused for another reason: ``550 5.7.1`` with the reason slug;
* control-api or the object store unavailable: ``451``, and the sending server tries again later.

The message ID given to control-api is the SHA-256 of the message as received. A sending server's retry carries the
same bytes (its own ``Received`` headers are added before it sends), so it finds the upload the first attempt made
and finishes it instead of making a second one; two different messages differ at least in ``Date`` and
``Message-ID``.

Recipients are not checked one by one at ``RCPT`` time: control-api decides for the whole message, once.
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Callable
from typing import Any

from aiosmtpd.smtp import SMTP, Envelope, Session

from mail_in.control import ControlClient, ControlRejectedError, ControlUnavailableError, Offer
from mail_in.delivery import deliver
from mail_in.headers import summarize
from mail_in.store import Staging, StoreUnavailableError

log = logging.getLogger(__name__)

MAX_RECIPIENTS = 100


def message_id(raw: bytes) -> str:
    """The same message always gets the same ID, so a retried transaction is idempotent."""
    return hashlib.sha256(raw).hexdigest()


class Handler:
    def __init__(self, control: ControlClient, staging: Staging) -> None:
        self.control = control
        self.staging = staging

    async def handle_RCPT(  # noqa: N802 - aiosmtpd's hook name
        self, server: SMTP, session: Session, envelope: Envelope, address: str, rcpt_options: list[str]
    ) -> str:
        if len(envelope.rcpt_tos) >= MAX_RECIPIENTS:
            return "452 4.5.3 Too many recipients"
        envelope.rcpt_tos.append(address)
        return "250 OK"

    async def handle_DATA(self, server: SMTP, session: Session, envelope: Envelope) -> str:  # noqa: N802
        raw = envelope.original_content or envelope.content
        if not isinstance(raw, bytes) or not raw:
            return "554 5.6.0 No message"
        summary = summarize(raw)
        offer = Offer(
            message_id=message_id(raw),
            size=len(raw),
            mail_from=envelope.mail_from or None,
            from_=summary.from_,
            subject=summary.subject,
            recipients=tuple(envelope.rcpt_tos),
        )

        async def write(key: str) -> None:
            await self.staging.put(key, raw)

        try:
            outcome = await deliver(offer, write, self.control)
        except (ControlUnavailableError, StoreUnavailableError) as exc:
            log.warning("message deferred", extra={"cause": type(exc).__name__})
            return "451 4.3.0 Temporary failure, try again later"
        except ControlRejectedError:
            log.error("control-api refused the mail adapter's request")
            return "451 4.3.5 Receiver misconfigured, try again later"
        if outcome.accepted:
            return "250 2.0.0 Message accepted"
        if outcome.only_unknown_recipients:
            return "550 5.1.1 No such recipient"
        return f"550 5.7.1 Message refused ({outcome.refused[0].reason})"


def smtp_factory(handler: Handler, *, hostname: str, max_bytes: int) -> Callable[[], Any]:
    """A protocol factory for ``loop.create_server``: one :class:`SMTP` per connection, ``SIZE`` advertised."""

    def make() -> SMTP:
        return SMTP(
            handler, data_size_limit=max_bytes, hostname=hostname, ident="DCS mail-in", decode_data=False
        )

    return make

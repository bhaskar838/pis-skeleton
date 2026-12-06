"""One delivery, the same for both receivers: ask control-api, write the message where it says, report back."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from mail_in.control import Accepted, ControlClient, Offer, Refused

log = logging.getLogger(__name__)

UNKNOWN_RECIPIENT = "unknown-recipient"

# Writes the raw message to one staging key (a put of the bytes received, or a copy of SES's object).
WriteMessage = Callable[[str], Awaitable[None]]


@dataclass(frozen=True)
class Outcome:
    accepted: tuple[Accepted, ...]
    refused: tuple[Refused, ...]
    started: int

    @property
    def only_unknown_recipients(self) -> bool:
        return not self.accepted and all(r.reason == UNKNOWN_RECIPIENT for r in self.refused)


async def deliver(offer: Offer, write: WriteMessage, control: ControlClient) -> Outcome:
    """Raises ``ControlUnavailableError`` / ``StoreUnavailableError`` when the message should be tried again later.

    Retrying is safe: the same message ID finds the same uploads, and an upload whose bytes were already reported
    (no longer ``uploading``) is neither written nor reported again."""
    answer = await control.accept(offer)
    pending = [a for a in answer.accepted if a.status == "uploading"]
    for item in pending:
        await write(item.staging_key)
    started = (
        await control.received(offer.message_id, [(a.upload_id, offer.size) for a in pending])
        if pending
        else 0
    )
    log.info(
        "message delivered",
        extra={"accepted": len(answer.accepted), "refused": len(answer.refused), "started": started},
    )
    return Outcome(accepted=answer.accepted, refused=answer.refused, started=started)

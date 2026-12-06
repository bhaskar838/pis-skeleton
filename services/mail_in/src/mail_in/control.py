"""control-api's ``/internal/mail`` routes, as the adapter calls them (protocol: ``control_api.inbound``)."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

import httpx

HOOK_KEY_HEADER = "X-DCS-Hook-Key"


class ControlUnavailableError(Exception):
    """control-api did not answer, or answered 5xx: try the message again later."""


class ControlRejectedError(Exception):
    """control-api refused the request itself (4xx): retrying the same request cannot help."""


@dataclass(frozen=True)
class Offer:
    """What the adapter knows about one message before anyone has read its body."""

    message_id: str
    size: int
    mail_from: str | None
    from_: tuple[str, ...]
    subject: str | None
    recipients: tuple[str, ...]
    auth: dict[str, str | None] | None = None


@dataclass(frozen=True)
class Accepted:
    recipient: str
    upload_id: uuid.UUID
    staging_key: str
    status: str


@dataclass(frozen=True)
class Refused:
    recipient: str
    reason: str


@dataclass(frozen=True)
class Answer:
    accepted: tuple[Accepted, ...]
    refused: tuple[Refused, ...]


class ControlClient:
    def __init__(
        self, base_url: str, secret: str, *, client: httpx.AsyncClient | None = None, timeout: float = 30.0
    ):
        self._client = client or httpx.AsyncClient(base_url=base_url, timeout=timeout)
        self._headers = {HOOK_KEY_HEADER: secret}

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        try:
            r = await self._client.post(path, json=body, headers=self._headers)
        except httpx.HTTPError as exc:
            raise ControlUnavailableError(type(exc).__name__) from None
        if r.status_code >= 500:
            raise ControlUnavailableError(f"HTTP {r.status_code}")
        if r.status_code >= 400:
            # 404 also means a wrong key: the route hides itself without it.
            raise ControlRejectedError(f"HTTP {r.status_code}")
        out: dict[str, Any] = r.json()
        return out

    async def accept(self, offer: Offer) -> Answer:
        body: dict[str, Any] = {
            "message_id": offer.message_id,
            "size": offer.size,
            "mail_from": offer.mail_from,
            "from": list(offer.from_),
            "subject": offer.subject,
            "recipients": list(offer.recipients),
            "auth": offer.auth,
        }
        out = await self._post("/internal/mail/accept", body)
        return Answer(
            accepted=tuple(
                Accepted(a["recipient"], uuid.UUID(a["upload_id"]), a["staging_key"], a["status"])
                for a in out["accepted"]
            ),
            refused=tuple(Refused(r["recipient"], r["reason"]) for r in out["refused"]),
        )

    async def received(self, message_id: str, uploads: list[tuple[uuid.UUID, int]]) -> int:
        body = {"message_id": message_id, "uploads": [{"upload_id": str(u), "size": s} for u, s in uploads]}
        out = await self._post("/internal/mail/received", body)
        return int(out["started"])

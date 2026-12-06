"""control-api's ``/internal/sftp`` routes, as the gateway calls them (protocol: ``control_api.sftp``)."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

import httpx

HOOK_KEY_HEADER = "X-DCS-Hook-Key"
_PROBLEM_BASE = "https://errors.dcs-pis.app/"


class ControlUnavailableError(Exception):
    """control-api did not answer, or answered 5xx: the client may try again later."""


class ControlRefusedError(Exception):
    """control-api refused the request (4xx). ``slug`` is its problem type, e.g. ``too-many-uploads``."""

    def __init__(self, status: int, slug: str) -> None:
        super().__init__(f"HTTP {status} {slug}")
        self.status = status
        self.slug = slug


@dataclass(frozen=True)
class Opened:
    """An upload in ``uploading`` state: where its bytes go, and the most it may hold."""

    upload_id: uuid.UUID
    staging_key: str
    max_bytes: int


def _slug(response: httpx.Response) -> str:
    try:
        kind = str(response.json().get("type", ""))
    except ValueError:
        return "error"
    return kind.removeprefix(_PROBLEM_BASE) or "error"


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
            # 404 also means a wrong key: the routes hide themselves without it.
            raise ControlRefusedError(r.status_code, _slug(r))
        if r.status_code == 204:
            return {}
        out: dict[str, Any] = r.json()
        return out

    async def login(self, username: str, fingerprint: str) -> uuid.UUID | None:
        """The key's ID when ``username`` may log in with the key of ``fingerprint``, else None."""
        out = await self._post("/internal/sftp/login", {"username": username, "fingerprint": fingerprint})
        return uuid.UUID(out["key_id"]) if out.get("allowed") else None

    async def open(self, key_id: uuid.UUID, filename: str) -> Opened:
        out = await self._post("/internal/sftp/open", {"key_id": str(key_id), "filename": filename})
        return Opened(uuid.UUID(out["upload_id"]), out["staging_key"], int(out["max_bytes"]))

    async def received(
        self, key_id: uuid.UUID, upload_id: uuid.UUID, size: int, filename: str | None = None
    ) -> bool:
        body: dict[str, Any] = {"key_id": str(key_id), "upload_id": str(upload_id), "size": size}
        if filename is not None:
            body["filename"] = filename
        out = await self._post("/internal/sftp/received", body)
        return bool(out["started"])

    async def cancel(self, key_id: uuid.UUID, upload_id: uuid.UUID, reason: str) -> None:
        await self._post(
            "/internal/sftp/cancel", {"key_id": str(key_id), "upload_id": str(upload_id), "reason": reason}
        )

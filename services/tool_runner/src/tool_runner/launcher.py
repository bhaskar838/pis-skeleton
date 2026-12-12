"""The sandbox launcher's client (P3-T7b2, ADR-0086, ADR-0088): its Unix socket and three calls.

- ``events``: ``POST /v1/runs`` with a RunSpec, then the run's NDJSON events as they come. A 422 (the spec breaks the
  launcher's rules) is ``LauncherRefused`` with its ``path: rule`` problems, which hold no values. A 409 (the run ID is
  still taken: an earlier attempt's sandbox is still there) and a 429 (every slot is taken) are ``LauncherBusy``: the
  activity removes what is left and its retry waits.
- ``out``: a finished run's ``/dcs/out`` as a tar, written into a file the caller gives, at most ``max_bytes``.
- ``remove``: ``DELETE``, after ``out`` or after anything went wrong. The launcher also removes the run when the
  caller goes away mid-run.

Events are the tool's output as much as the launcher's (``line``, ``stderr_tail``): the caller logs none of it.
"""

from __future__ import annotations

import json
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from typing import IO, Any, Final

import httpx

BASE_URL: Final = "http://launcher"
CONNECT_TIMEOUT_S: Final = 10.0


class LauncherError(Exception):
    """The launcher failed or could not be reached; another try may work."""


class LauncherBusy(LauncherError):  # noqa: N818 - the launcher's own word for 429
    def __init__(self, status: int) -> None:
        super().__init__(f"the launcher answered {status}")
        self.status = status


class LauncherRefused(LauncherError):  # noqa: N818
    """The spec breaks the launcher's rules; the same spec always will."""

    def __init__(self, problems: list[str]) -> None:
        super().__init__("the launcher refused the run")
        self.problems = problems


class OutTooLarge(LauncherError):  # noqa: N818 - a launcher error like the others
    pass


@dataclass(frozen=True)
class Launcher:
    socket: str
    transport: httpx.AsyncBaseTransport | None = None  # tests give one; otherwise the Unix socket

    def _client(self, read_timeout_s: float | None) -> httpx.AsyncClient:
        transport = self.transport or httpx.AsyncHTTPTransport(uds=self.socket)
        timeout = httpx.Timeout(CONNECT_TIMEOUT_S, read=read_timeout_s)
        return httpx.AsyncClient(transport=transport, base_url=BASE_URL, timeout=timeout)

    async def events(self, spec: dict[str, Any], *, read_timeout_s: float) -> AsyncGenerator[dict[str, Any]]:
        """The run's events; ``read_timeout_s`` bounds the wait for each (the launcher ends a run at its timeout)."""
        try:
            async with (
                self._client(read_timeout_s) as client,
                client.stream("POST", "/v1/runs", json=spec) as response,
            ):
                if response.status_code != 200:
                    await response.aread()
                    raise _error(response)
                async for line in response.aiter_lines():
                    if not line.strip():
                        continue
                    try:
                        event = json.loads(line)
                    except json.JSONDecodeError:
                        raise LauncherError("the launcher sent a line that is not JSON") from None
                    if isinstance(event, dict):
                        yield event
        except httpx.HTTPError as e:
            raise LauncherError(f"launcher: {type(e).__name__}") from None

    async def out(self, run_id: str, into: IO[bytes], *, max_bytes: int) -> None:
        """Writes the run's ``/dcs/out`` tar into ``into`` and rewinds it."""
        total = 0
        try:
            async with (
                self._client(60.0) as client,
                client.stream("GET", f"/v1/runs/{run_id}/out") as response,
            ):
                if response.status_code != 200:
                    raise LauncherError(f"the launcher answered {response.status_code} for the run's output")
                async for chunk in response.aiter_bytes():
                    total += len(chunk)
                    if total > max_bytes:
                        raise OutTooLarge("the run's output is larger than its cap")
                    into.write(chunk)
        except httpx.HTTPError as e:
            raise LauncherError(f"launcher: {type(e).__name__}") from None
        into.seek(0)

    async def remove(self, run_id: str) -> None:
        try:
            async with self._client(60.0) as client:
                response = await client.delete(f"/v1/runs/{run_id}")
        except httpx.HTTPError as e:
            raise LauncherError(f"launcher: {type(e).__name__}") from None
        if response.status_code != 204:
            raise LauncherError(f"the launcher answered {response.status_code} to a removal")


def _error(response: httpx.Response) -> LauncherError:
    if response.status_code == 422:
        try:
            errors = response.json().get("errors", [])
        except (ValueError, AttributeError):
            errors = []
        return LauncherRefused([e for e in errors if isinstance(e, str)][:20])
    if response.status_code in (409, 429):
        return LauncherBusy(response.status_code)
    return LauncherError(f"the launcher answered {response.status_code}")

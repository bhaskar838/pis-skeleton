"""The few Docker Engine API calls the launcher makes (API 1.45, Docker 26 or later: an internal network's embedded
DNS no longer forwards outside), over the daemon's Unix socket. Errors are ``DockerError`` with the call and the
status, never the daemon's message (it can quote an image reference or a path)."""

from __future__ import annotations

import json
import struct
from collections.abc import AsyncGenerator, Mapping
from typing import Any, Final

import httpx

API: Final = "v1.45"
STDOUT: Final = 1
STDERR: Final = 2
# Logs are followed and waits last as long as the tool runs: no read timeout. Calls set their own.
STREAMS: Final = httpx.Timeout(60.0, read=None)


class DockerError(Exception):
    def __init__(self, call: str, status: int | None = None) -> None:
        super().__init__(f"{call}: {status if status is not None else 'no answer'}")
        self.call = call
        self.status = status


class Docker:
    def __init__(self, client: httpx.AsyncClient) -> None:
        self.client = client

    @classmethod
    def over_socket(cls, path: str) -> Docker:
        transport = httpx.AsyncHTTPTransport(uds=path)
        return cls(httpx.AsyncClient(transport=transport, base_url=f"http://docker/{API}", timeout=STREAMS))

    async def close(self) -> None:
        await self.client.aclose()

    async def _call(
        self,
        call: str,
        method: str,
        url: str,
        *,
        ok: tuple[int, ...] = (200, 201, 204),
        params: Mapping[str, Any] | None = None,
        json_body: Any = None,
        content: bytes | None = None,
        headers: Mapping[str, str] | None = None,
        seconds: float | None = 60.0,
    ) -> httpx.Response:
        try:
            r = await self.client.request(
                method, url, params=params, json=json_body, content=content, headers=headers, timeout=seconds
            )
        except httpx.HTTPError:
            raise DockerError(call) from None
        if r.status_code not in ok:
            raise DockerError(call, r.status_code)
        return r

    # ------------------------------------------------------------------------------------------- daemon
    async def version(self) -> dict[str, Any]:
        found: dict[str, Any] = (await self._call("version", "GET", "/version")).json()
        return found

    async def info(self) -> dict[str, Any]:
        found: dict[str, Any] = (await self._call("info", "GET", "/info")).json()
        return found

    async def pull(self, repository: str, digest: str, *, seconds: float) -> None:
        """Pulls ``repository@digest``; the daemon reports failures inside its progress stream."""
        params = {"fromImage": repository, "tag": digest}
        try:
            async with self.client.stream("POST", "/images/create", params=params, timeout=seconds) as r:
                if r.status_code != 200:
                    raise DockerError("pull", r.status_code)
                async for line in r.aiter_lines():
                    if line.strip() and "error" in json.loads(line):
                        raise DockerError("pull", 200)
        except httpx.HTTPError:
            raise DockerError("pull") from None

    # ------------------------------------------------------------------------------- volumes, networks
    async def create_volume(self, body: dict[str, Any]) -> None:
        await self._call("create volume", "POST", "/volumes/create", json_body=body)

    async def remove_volume(self, name: str) -> None:
        await self._call(
            "remove volume", "DELETE", f"/volumes/{name}", ok=(204, 404), params={"force": "true"}
        )

    async def create_network(self, body: dict[str, Any]) -> None:
        await self._call("create network", "POST", "/networks/create", json_body=body)

    async def connect(self, network: str, container: str) -> None:
        await self._call(
            "connect", "POST", f"/networks/{network}/connect", json_body={"Container": container}
        )

    async def remove_network(self, name: str) -> None:
        await self._call("remove network", "DELETE", f"/networks/{name}", ok=(204, 404))

    # -------------------------------------------------------------------------------------- containers
    async def create(self, name: str, body: dict[str, Any]) -> str:
        r = await self._call(
            "create container", "POST", "/containers/create", params={"name": name}, json_body=body
        )
        found: str = r.json()["Id"]
        return found

    async def start(self, name: str) -> None:
        await self._call("start", "POST", f"/containers/{name}/start", ok=(204, 304))

    async def wait(self, name: str, *, seconds: float | None) -> int:
        r = await self._call("wait", "POST", f"/containers/{name}/wait", seconds=seconds)
        code: int = r.json()["StatusCode"]
        return code

    async def kill(self, name: str) -> None:
        await self._call("kill", "POST", f"/containers/{name}/kill", ok=(204, 404, 409))

    async def inspect(self, name: str) -> dict[str, Any]:
        found: dict[str, Any] = (await self._call("inspect", "GET", f"/containers/{name}/json")).json()
        return found

    async def remove(self, name: str) -> None:
        params = {"force": "true", "v": "false"}
        await self._call("remove container", "DELETE", f"/containers/{name}", ok=(204, 404), params=params)

    async def put_archive(self, name: str, path: str, tar: bytes) -> None:
        headers = {"Content-Type": "application/x-tar"}
        await self._call(
            "put archive",
            "PUT",
            f"/containers/{name}/archive",
            params={"path": path},
            content=tar,
            headers=headers,
        )

    async def get_archive(self, name: str, path: str) -> AsyncGenerator[bytes]:
        """``path`` in the container as a tar stream."""
        try:
            async with self.client.stream("GET", f"/containers/{name}/archive", params={"path": path}) as r:
                if r.status_code != 200:
                    raise DockerError("get archive", r.status_code)
                async for chunk in r.aiter_bytes():
                    yield chunk
        except httpx.HTTPError:
            raise DockerError("get archive") from None

    async def logs(self, name: str) -> AsyncGenerator[tuple[int, bytes]]:
        """The container's stdout and stderr from its start, followed until it ends: ``(stream, bytes)`` frames."""
        params = {"follow": "true", "stdout": "true", "stderr": "true"}
        try:
            async with self.client.stream("GET", f"/containers/{name}/logs", params=params) as r:
                if r.status_code != 200:
                    raise DockerError("logs", r.status_code)
                buffer = b""
                async for chunk in r.aiter_bytes():
                    buffer += chunk
                    while len(buffer) >= 8:
                        stream, size = buffer[0], struct.unpack(">I", buffer[4:8])[0]
                        if len(buffer) < 8 + size:
                            break
                        yield stream, buffer[8 : 8 + size]
                        buffer = buffer[8 + size :]
        except httpx.HTTPError:
            raise DockerError("logs") from None

    async def labelled(self, kind: str, label: str) -> list[dict[str, Any]]:
        """Containers (all, running or not), networks or volumes carrying ``label`` (``key=value``)."""
        filters = json.dumps({"label": [label]})
        params: dict[str, str] = {"filters": filters}
        if kind == "containers":
            params["all"] = "true"
        r = await self._call(
            f"list {kind}", "GET", f"/{kind}/json" if kind == "containers" else f"/{kind}", params=params
        )
        body = r.json()
        found: list[dict[str, Any]] = (body["Volumes"] or []) if kind == "volumes" else body
        return found

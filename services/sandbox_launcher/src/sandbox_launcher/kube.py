"""The few Kubernetes API calls the Kubernetes backend makes (P3-T7e2, ADR-0114), as the launcher's own service account
(a Role in the sandbox namespace: jobs, pods and their logs and exec, secrets and network policies; nothing else).

REST over ``httpx``; a pod's logs followed as a stream; ``exec`` over a WebSocket (``v4.channel.k8s.io``), which is
how the launcher reads a finished run's ``/dcs/out``. The token is read from its file on every call (Kubernetes
rotates projected tokens). Errors are ``KubeError`` with the call and the status, never the API's message (it can
quote an image reference or a name).
"""

from __future__ import annotations

import json
import ssl
from collections.abc import AsyncGenerator, Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, Final
from urllib.parse import urlencode, urlsplit, urlunsplit

import httpx
from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException
from websockets.typing import Subprotocol

from sandbox_launcher.docker import DockerError

STREAMS: Final = httpx.Timeout(60.0, read=None)  # logs are followed for as long as the tool runs
EXEC_PROTOCOL: Final = Subprotocol("v4.channel.k8s.io")
STDOUT_CHANNEL: Final = 1
ERROR_CHANNEL: Final = 3


class KubeError(DockerError):
    """A failed call: ``call`` and ``status`` only, like ``DockerError``, so a run's events and the app treat both
    backends alike."""


class Kube:
    def __init__(
        self,
        client: httpx.AsyncClient,
        token: Callable[[], str],
        *,
        tls: ssl.SSLContext | None = None,
    ) -> None:
        self.client = client
        self._token = token
        self._tls = tls

    @classmethod
    def in_cluster(cls, api: str, token_file: str, ca_file: str) -> Kube:
        """As a pod's service account: the API's URL, the projected token's file and the cluster's CA."""
        tls = ssl.create_default_context(cafile=ca_file)
        client = httpx.AsyncClient(base_url=api, verify=tls, timeout=STREAMS)
        return cls(client, lambda: Path(token_file).read_text(encoding="utf-8").strip(), tls=tls)

    async def close(self) -> None:
        await self.client.aclose()

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._token()}"}

    async def _call(
        self,
        call: str,
        method: str,
        url: str,
        *,
        ok: tuple[int, ...] = (200, 201),
        params: Mapping[str, Any] | None = None,
        json_body: Any = None,
        seconds: float | None = 60.0,
    ) -> httpx.Response:
        try:
            r = await self.client.request(
                method, url, params=params, json=json_body, headers=self._headers(), timeout=seconds
            )
        except (httpx.HTTPError, OSError):
            raise KubeError(call) from None
        if r.status_code not in ok:
            raise KubeError(call, r.status_code)
        return r

    async def version(self) -> dict[str, Any]:
        found: dict[str, Any] = (await self._call("version", "GET", "/version")).json()
        return found

    async def get(self, call: str, path: str) -> dict[str, Any]:
        found: dict[str, Any] = (await self._call(call, "GET", path)).json()
        return found

    async def create(self, call: str, path: str, body: dict[str, Any]) -> dict[str, Any]:
        found: dict[str, Any] = (await self._call(call, "POST", path, json_body=body)).json()
        return found

    async def delete(self, call: str, path: str) -> None:
        """Deletes now (no grace period) and what it owns in the background; a missing object is no error."""
        body = {
            "kind": "DeleteOptions",
            "apiVersion": "v1",
            "gracePeriodSeconds": 0,
            "propagationPolicy": "Background",
        }
        await self._call(call, "DELETE", path, ok=(200, 202, 404), json_body=body)

    async def labelled(self, call: str, path: str, selector: str) -> list[dict[str, Any]]:
        """The objects under ``path`` whose labels match ``selector`` (one page: a launcher's own objects are few)."""
        found = await self._call(call, "GET", path, params={"labelSelector": selector, "limit": 500})
        items: list[dict[str, Any]] = found.json().get("items") or []
        return items

    async def logs(self, namespace: str, pod: str, container: str) -> AsyncGenerator[bytes]:
        """A container's output (stdout and stderr, as the kubelet keeps them), followed until it ends."""
        url = f"/api/v1/namespaces/{namespace}/pods/{pod}/log"
        params = {"container": container, "follow": "true"}
        try:
            async with self.client.stream("GET", url, params=params, headers=self._headers()) as r:
                if r.status_code != 200:
                    raise KubeError("logs", r.status_code)
                async for chunk in r.aiter_bytes():
                    yield chunk
        except httpx.HTTPError:
            raise KubeError("logs") from None

    async def exec(
        self, namespace: str, pod: str, container: str, command: Sequence[str]
    ) -> AsyncGenerator[bytes]:
        """Runs ``command`` in a running container and yields what it writes to stdout; ``KubeError("exec")`` when
        it cannot run or does not end with success (its stderr is never read out)."""
        query = urlencode(
            [("container", container), ("stdout", "true"), ("stderr", "true")]
            + [("command", c) for c in command]
        )
        base = urlsplit(str(self.client.base_url))
        scheme = "wss" if base.scheme == "https" else "ws"
        path = f"{base.path.rstrip('/')}/api/v1/namespaces/{namespace}/pods/{pod}/exec"
        url = urlunsplit((scheme, base.netloc, path, query, ""))
        status: dict[str, Any] | None = None
        try:
            async with connect(
                url,
                additional_headers=self._headers(),
                subprotocols=[EXEC_PROTOCOL],
                ssl=self._tls if scheme == "wss" else None,
                max_size=None,
                open_timeout=30,
            ) as ws:
                async for message in ws:
                    if not isinstance(message, bytes) or not message:
                        continue
                    channel, data = message[0], message[1:]
                    if channel == STDOUT_CHANNEL and data:
                        yield data
                    elif channel == ERROR_CHANNEL and data:
                        status = json.loads(data)
        except (WebSocketException, OSError, json.JSONDecodeError):
            raise KubeError("exec") from None
        if status is None or status.get("status") != "Success":
            raise KubeError("exec")

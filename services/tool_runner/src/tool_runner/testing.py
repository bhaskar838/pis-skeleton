"""Test helpers (ADR-0088): a valid InsightResult, a ``/dcs/out`` tar as the launcher sends it, and a fake launcher.

``FakeLauncher`` answers the launcher's three routes through ``httpx.MockTransport``: ``POST /v1/runs`` with
``status`` (and ``problems`` for a 422) or the ``events`` as NDJSON, ``GET .../out`` with ``out`` and ``DELETE`` with
204. It keeps every spec it was given and every run it removed, and calls ``on_start`` with the spec before it
answers, which is when a real tool would run: a test checks there what the run's login can do.
"""

from __future__ import annotations

import io
import json
import tarfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import httpx

from tool_runner.launcher import Launcher

EXIT_OK: dict[str, Any] = {
    "event": "exit",
    "code": 0,
    "timed_out": False,
    "oom_killed": False,
    "seconds": 1.25,
    "rejected_lines": 0,
    "stderr_tail": "",
}


def result_doc(run_id: str, tool_id: str = "ref.echo", **changes: Any) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "eri_version": "1.0",
        "run_id": run_id,
        "tool_id": tool_id,
        "status": "ok",
        "generated_at": "2026-12-12T10:00:00Z",
        "insights": [
            {
                "id": "echo",
                "title": "Echo",
                "summary": "What the run was given.",
                "importance": "low",
                "blocks": [{"type": "narrative", "markdown": "hello"}],
            }
        ],
    }
    return doc | changes


def out_tar(files: dict[str, bytes], *, links: dict[str, str] | None = None) -> bytes:
    """A tar with ``files`` under ``out/`` (``result.json``, ``artifacts/x.csv``), and symbolic ``links``."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        folder = tarfile.TarInfo("out")
        folder.type = tarfile.DIRTYPE
        tar.addfile(folder)
        for name, data in files.items():
            info = tarfile.TarInfo(name if name.startswith(("out/", "/", "../")) else f"out/{name}")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        for name, target in (links or {}).items():
            link = tarfile.TarInfo(f"out/{name}")
            link.type, link.linkname = tarfile.SYMTYPE, target
            tar.addfile(link)
    return buffer.getvalue()


@dataclass
class FakeLauncher:
    events: list[dict[str, Any]] = field(
        default_factory=lambda: [{"event": "accepted"}, {"event": "started"}, dict(EXIT_OK)]
    )
    out: bytes = b""
    status: int = 200
    problems: list[str] = field(default_factory=list)
    out_status: int = 200
    remove_status: int = 204
    on_start: Callable[[dict[str, Any]], Awaitable[None]] | None = None
    specs: list[dict[str, Any]] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)

    def launcher(self) -> Launcher:
        return Launcher("/nowhere.sock", transport=httpx.MockTransport(self.handle))

    async def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "POST" and path == "/v1/runs":
            spec = json.loads(request.content)
            self.specs.append(spec)
            if self.status != 200:
                return httpx.Response(self.status, json={"status": self.status, "errors": self.problems})
            if self.on_start is not None:
                await self.on_start(spec)
            body = "".join(json.dumps(e) + "\n" for e in self.events)
            return httpx.Response(200, text=body, headers={"content-type": "application/x-ndjson"})
        if request.method == "GET" and path.endswith("/out"):
            return httpx.Response(self.out_status, content=self.out if self.out_status == 200 else b"")
        if request.method == "DELETE":
            self.removed.append(path.rsplit("/", 1)[-1])
            return httpx.Response(self.remove_status)
        return httpx.Response(404)

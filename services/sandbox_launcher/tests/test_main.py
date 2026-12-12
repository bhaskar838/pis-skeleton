"""``python -m sandbox_launcher``: the API on its Unix socket, nothing on TCP."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest
import uvicorn

from sandbox_launcher import __main__ as entry


def test_it_serves_the_api_on_the_socket_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    socket = tmp_path / "run" / "launcher.sock"
    socket.parent.mkdir()
    socket.write_text("stale")  # what a previous process left
    monkeypatch.setenv("DCS_LAUNCHER_SOCKET", str(socket))
    served: list[uvicorn.Config] = []

    def fake_run(server: uvicorn.Server, *args: Any) -> None:
        served.append(server.config)

    monkeypatch.setattr(uvicorn.Server, "run", fake_run)
    monkeypatch.setattr(entry, "configure_logging", lambda *a: None)
    masks: list[int] = []
    monkeypatch.setattr(os, "umask", masks.append)
    entry.run()
    assert masks == [0o007]  # the socket: owner and group only
    (config,) = served
    assert config.uds == str(socket) and not socket.exists() and config.access_log is False

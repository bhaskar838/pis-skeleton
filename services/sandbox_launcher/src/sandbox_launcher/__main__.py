"""``python -m sandbox_launcher``: serve the launcher's API on its Unix socket (ADR-0086)."""

from __future__ import annotations

import os
from pathlib import Path

import uvicorn

from dcs_common.logging import configure_logging
from sandbox_launcher.app import create_app
from sandbox_launcher.settings import LauncherSettings


def run() -> None:
    settings = LauncherSettings()
    configure_logging("sandbox-launcher", settings.log_level)
    socket = Path(settings.socket)
    socket.parent.mkdir(parents=True, exist_ok=True)
    socket.unlink(missing_ok=True)
    config = uvicorn.Config(create_app(settings), uds=str(socket), log_config=None, access_log=False)
    server = uvicorn.Server(config)
    os.umask(0o007)  # the socket: owner and group (the tool runner's, through compose's group_add) only
    server.run()


if __name__ == "__main__":
    run()

"""``python -m sftp_gateway``: the SFTP drop's SSH listener."""

from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path

import asyncssh

from dcs_common.logging import configure_logging
from sftp_gateway.control import ControlClient
from sftp_gateway.server import Gateway, listen
from sftp_gateway.settings import SftpGatewaySettings, get_settings
from sftp_gateway.store import Staging, s3_client

log = logging.getLogger(__name__)


def load_host_key(path: Path, *, generate: bool) -> asyncssh.SSHKey:
    """The server's Ed25519 identity. Generated on first start only where ``generate`` is allowed (dev, CI); a
    staging or production gateway without its key refuses to start rather than present a new identity."""
    if not path.exists():
        if not generate:
            raise SystemExit(f"The SFTP host key is missing: {path}")
        key = asyncssh.generate_private_key("ssh-ed25519")
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:  # another process made it first
            return asyncssh.read_private_key(path)
        with os.fdopen(fd, "wb") as f:
            f.write(key.export_private_key())
        return key
    return asyncssh.read_private_key(path)


async def serve(settings: SftpGatewaySettings) -> None:
    # Settings are checked before any client exists (boto3 would start looking for credentials).
    secret = settings.sftp_hook_secret.get_secret_value()
    if not secret:
        raise SystemExit("DCS_SFTP_HOOK_SECRET is required")
    host_key = load_host_key(Path(settings.sftp_host_key_path), generate=not settings.is_production_like)
    # Tenants compare this with what their client shows on the first connection (panel: wheels.sftp_host_key).
    log.info("sftp host key", extra={"fingerprint": host_key.get_fingerprint("sha256")})
    control = ControlClient(settings.control_api_url, secret, timeout=settings.control_timeout_s)
    gateway = Gateway(
        control,
        Staging(s3_client(settings), settings.s3_bucket),
        max_connections=settings.sftp_max_connections,
        max_open_files=settings.sftp_max_open_files,
    )
    try:
        server = await listen(gateway, settings.sftp_listen_host, settings.sftp_port, [host_key])
        log.info("sftp-gateway listening", extra={"port": settings.sftp_port})
        await server.wait_closed()
    finally:
        await control.aclose()


def run() -> None:
    settings = get_settings()
    configure_logging(settings.service_name, settings.log_level)
    asyncio.run(serve(settings))


if __name__ == "__main__":
    run()

"""Deployment settings of the SFTP gateway. Product limits (largest file, transfers per organisation, files per
hour) are panel settings that control-api applies; nothing here decides whether a file is accepted."""

from __future__ import annotations

from functools import lru_cache

from pydantic import Field, SecretStr

from dcs_common.settings import DcsSettings


class SftpGatewaySettings(DcsSettings):
    service_name: str = "sftp-gateway"

    # --- the SSH listener
    sftp_listen_host: str = "127.0.0.1"
    sftp_port: int = Field(default=2222, ge=1, le=65535)
    # The server's identity. Outside staging and production a missing key is generated here on first start (a
    # compose volume keeps it); in staging and production it is mounted from a secret and must exist.
    sftp_host_key_path: str = "/data/ssh_host_ed25519_key"
    # Capacity of one gateway process: connections (authenticated or not) and files being written at once.
    sftp_max_connections: int = Field(default=200, ge=1, le=10_000)
    sftp_max_open_files: int = Field(default=64, ge=1, le=10_000)

    # --- control-api (its /internal/sftp routes, with their own key)
    control_api_url: str = "http://localhost:8000"
    sftp_hook_secret: SecretStr = SecretStr("")
    control_timeout_s: float = Field(default=30.0, gt=0)

    # --- object store: the platform bucket's staging prefix
    s3_endpoint: str | None = "http://localhost:9000"
    s3_bucket: str = "dcs-data-local"
    s3_access_key: SecretStr = SecretStr("")
    s3_secret_key: SecretStr = SecretStr("")
    aws_region: str = "ap-south-1"


@lru_cache(maxsize=1)
def get_settings() -> SftpGatewaySettings:
    return SftpGatewaySettings()

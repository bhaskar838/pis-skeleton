"""Sandbox settings: deployment-owned (they size the sandbox container; ADR-0011 §3, ADR-0013)."""

from __future__ import annotations

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class SandboxSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="DCS_SANDBOX_", extra="ignore")

    socket: str = "/run/dcs-parse/sandbox.sock"
    scratch: str = "/scratch"  # disk-backed volume: received files (up to the upload limit) and Bronze output
    max_jobs: int = Field(default=2, ge=1, le=32)
    job_timeout_s: int = Field(default=3600, ge=1, le=6 * 3600)
    job_memory_mb: int = Field(default=1536, ge=128, le=65536)  # address-space limit of each job process
    max_input_mb: int = Field(default=102400, ge=1)
    max_output_file_mb: int = Field(default=8192, ge=1)  # largest file a job may write
    # "module:function" returning a Registry. Unset in every deployment (the build's default registry);
    # the isolation tests point it at parse_sandbox.testing:registry.
    registry: str | None = None
    log_level: str = Field(default="INFO", validation_alias="DCS_LOG_LEVEL")

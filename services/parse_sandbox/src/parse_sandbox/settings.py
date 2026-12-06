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
    # "module:function" returning a Registry. Unset: the build's default registry. The parse-docs sandbox sets
    # parse_docs.registry:registry (ADR-0028); the isolation tests point it at parse_sandbox.testing:registry.
    registry: str | None = None
    # Names of environment variables the job process may see besides what Python needs (comma-separated): the
    # parse-docs image's model path, offline flags and thread counts. Never credentials: the sandbox holds none.
    job_env: str = ""
    job_open_files: int = Field(
        default=256, ge=64, le=65536
    )  # LibreOffice and PyTorch need more than parsers
    # One parse or expand job, then the process exits and the container restarts (``restart: unless-stopped``): the
    # restore sandbox (ADR-0034), whose jobs start database servers, so nothing a job started outlives it. Later
    # connections are closed unanswered; the worker waits for the restarted sandbox.
    one_job: bool = False
    log_level: str = Field(default="INFO", validation_alias="DCS_LOG_LEVEL")

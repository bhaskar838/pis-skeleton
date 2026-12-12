"""Launcher settings: deployment-owned (ADR-0011 §3, ADR-0086). They describe this host's container runtime and set
ceilings no request may pass; the panel's compute caps, which the tool runner applies first, sit below them."""

from __future__ import annotations

from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class LauncherSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="DCS_LAUNCHER_", extra="ignore")

    socket: str = "/run/dcs-launcher/launcher.sock"  # shared with the tool runner only
    docker_socket: str = "/var/run/docker.sock"
    # The registry the daemon pulls tools from, as the daemon sees it: compose publishes it on 127.0.0.1:5000.
    registry: str = "localhost:5000"
    runtime: Literal["runc", "runsc"] = "runc"  # runsc: gVisor, where the daemon has it (P3-T7e)
    # The Docker network the tenant databases are on; a run's DB proxy joins it, the tool never does.
    db_network: str = "dcs-pis_default"
    # the only hosts a run's proxy may reach
    db_hosts: list[str] = Field(default_factory=lambda: ["postgres"])
    db_ports: list[int] = Field(default_factory=lambda: [5432])
    # The per-run sidecar (the DB proxy, and the holder of /dcs/in and /dcs/out): any image with Python 3.
    sidecar_image: str = "python:3.12-slim-bookworm"
    # labels this launcher's resources, so two launchers on one daemon never sweep each other's runs
    instance: str = Field(default="dcs", pattern=r"^[a-z0-9][a-z0-9-]{0,30}$")

    # ceilings
    max_runs: int = Field(default=4, ge=1, le=64)  # at once; more answer 429
    max_cpus: float = Field(default=4.0, gt=0, le=64)
    max_memory_mib: int = Field(default=8192, ge=64, le=262144)
    max_timeout_s: int = Field(default=3600, ge=1, le=6 * 3600)
    max_out_mib: int = Field(default=256, ge=1, le=4096)  # /dcs/out, a size-capped tmpfs
    in_mib: int = Field(default=16, ge=1, le=256)  # /dcs/in: request.json and drp.json
    pids: int = Field(default=256, ge=16, le=4096)
    tmp_mib: int = Field(default=64, ge=1, le=1024)  # /tmp, a tmpfs counted in the run's memory
    pull_timeout_s: int = Field(default=600, ge=10, le=3600)
    # a finished run's /dcs/out waits this long to be fetched
    keep_s: int = Field(default=600, ge=10, le=86400)
    log_level: str = Field(default="INFO", validation_alias="DCS_LOG_LEVEL")

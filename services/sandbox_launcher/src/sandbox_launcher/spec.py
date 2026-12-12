"""The one request the launcher accepts (plan D4, ADR-0086), and every rule it must keep before anything starts.

A request names an image only by repository and digest in the launcher's own registry, sets limits within the
launcher's ceilings, carries the run's ``request.json`` (a valid ToolRunRequest for the same run) and its DRP snapshot
when the request names one, and, when the tool reads the tenant database, the run's own credentials for an allowed
host. Nothing else reaches a container: no mounts, no environment, no command, no network but the run's own.
Problems are ``path: rule`` strings without values (a password is a value too).
"""

from __future__ import annotations

import json
from typing import Any, Final

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator

from dcs_contracts.tool_run_request import run_request_errors
from sandbox_launcher.settings import LauncherSettings

RUN_ID = r"^run_[0-9a-f]{32}$"
REPOSITORY: Final = r"^[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*(?:/[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*){0,4}$"
DIGEST: Final = r"^sha256:[0-9a-f]{64}$"
DB_NAME: Final = r"^[a-z][a-z0-9_]{0,62}$"
MAX_REQUEST_BYTES: Final = 64 * 1024


class ImageRef(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    repository: str = Field(max_length=255, pattern=REPOSITORY)
    digest: str = Field(pattern=DIGEST)


class Limits(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    cpus: float = Field(gt=0)
    memory_mib: int = Field(ge=64)
    timeout_s: int = Field(ge=1)
    out_mib: int = Field(ge=1)


class DbAccess(BaseModel):
    """The run's own login (plan D6), reached through the run's proxy; never logged."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    host: str = Field(min_length=1, max_length=253)
    port: int = Field(ge=1, le=65535)
    dbname: str = Field(pattern=DB_NAME)
    user: str = Field(pattern=DB_NAME)
    password: SecretStr

    @field_validator("password")
    @classmethod
    def _password_length(cls, value: SecretStr) -> SecretStr:
        # SecretStr does not take min_length / max_length; the message names no value
        if not 16 <= len(value.get_secret_value()) <= 200:
            raise ValueError("from 16 to 200 characters")
        return value


class RunSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")
    run_id: str = Field(pattern=RUN_ID)
    image: ImageRef
    limits: Limits
    request: dict[str, Any]
    drp: dict[str, Any] | None = None
    db: DbAccess | None = None

    @property
    def key(self) -> str:
        """The run's hex part, which names its containers, network and volumes."""
        return self.run_id.removeprefix("run_")


def problems(spec: RunSpec, settings: LauncherSettings) -> list[str]:
    """Every rule ``spec`` breaks (``path: rule``); empty when it may run."""
    found: list[str] = []
    lim = spec.limits
    for name, value, ceiling in (
        ("cpus", lim.cpus, settings.max_cpus),
        ("memory_mib", lim.memory_mib, settings.max_memory_mib),
        ("timeout_s", lim.timeout_s, settings.max_timeout_s),
        ("out_mib", lim.out_mib, settings.max_out_mib),
    ):
        if value > ceiling:
            found.append(f"/limits/{name}: above the launcher's ceiling")
    request_errors = run_request_errors(spec.request)
    for error in request_errors:
        path, _, rule = error.partition(": ")
        found.append(f"/request{'' if path == '/' else path}: {rule}")
    if not request_errors:
        if spec.request["run_id"] != spec.run_id:
            found.append("/request/run_id: not this run")
        if (spec.request["drp_snapshot_version"] is None) != (spec.drp is None):
            found.append("/drp: given exactly when the request names a DRP snapshot")
    if len(json.dumps(spec.request)) > MAX_REQUEST_BYTES:
        found.append("/request: larger than 64 KiB")
    if spec.drp is not None and len(json.dumps(spec.drp)) > settings.in_mib * 1024 * 1024 // 2:
        found.append("/drp: larger than /dcs/in allows")
    if spec.db is not None:
        if spec.db.host not in settings.db_hosts:
            found.append("/db/host: not a database host this launcher may reach")
        if spec.db.port not in settings.db_ports:
            found.append("/db/port: not an allowed port")
    return found

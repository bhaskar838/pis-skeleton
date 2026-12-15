"""The tool runner's process (``tool_runner.worker``, ADR-0088): what it is built from, and its sweep."""

from __future__ import annotations

import asyncio
import base64
import logging
import os
from datetime import timedelta
from pathlib import Path
from typing import Any

import asyncpg
import pytest
from pydantic import SecretStr

from control_api.entitlements import RedisCache
from control_api.realtime import RedisPublisher
from control_api.settings import ControlSettings
from tool_runner import worker
from tool_runner.artifacts import LazyClient
from tool_runner.credentials import RunLogins


def settings(tmp_path: Path, **changes: Any) -> ControlSettings:
    return ControlSettings(
        control_db_url=SecretStr("postgresql+asyncpg://dcs_control_tools@localhost:5432/dcs_control"),
        key_service="local",
        local_master_key=SecretStr(base64.b64encode(os.urandom(32)).decode()),
        local_key_dir=str(tmp_path),
        tenant_db_host="postgres",
        tenant_db_port=5432,
        launcher_socket="/run/dcs-launcher/launcher.sock",
        **changes,
    )


async def test_the_runner_reads_panel_values_and_makes_run_logins(tmp_path: Path) -> None:
    acts = worker.build_activities(settings(tmp_path, engine_runs_password="p@ss/word:1"))
    try:
        assert acts.all() == [acts.prepare, acts.attempt, acts.abandon, acts.scheduled]
        assert acts.config._values_only  # no sealed secrets: this role cannot read them
        assert acts.logins.dsn == "postgresql://dcs_engine_runs:p%40ss%2Fword%3A1@postgres:5432/postgres"
        assert acts.launcher.socket == "/run/dcs-launcher/launcher.sock" and acts.launcher.transport is None
        assert "p@ss" not in repr(acts.logins)
        assert isinstance(acts.cache, RedisCache)  # shared with control-api, which forgets after a change
        assert acts.entitlements.cache is acts.cache
        assert isinstance(acts.publisher, RedisPublisher)  # the runs' live events (ADR-0102)
        assert acts.artifacts is not None and acts.artifacts.bucket == "dcs-data-local"
        assert isinstance(acts.artifacts.s3, LazyClient)  # no credentials resolved before the first file
    finally:
        await acts.cache.close()
        await acts.publisher.close()
        await acts.db.dispose()


def test_the_runner_will_not_start_without_its_login(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError, match="DCS_ENGINE_RUNS_PASSWORD"):
        worker.build_activities(settings(tmp_path))


class Logins(RunLogins):
    def __init__(self, *answers: Any) -> None:
        super().__init__("postgresql://nowhere/postgres")
        object.__setattr__(self, "answers", list(answers))

    async def sweep(self, *, grace: timedelta = timedelta(0)) -> list[str]:
        answer = self.answers.pop(0)  # type: ignore[attr-defined]
        if isinstance(answer, BaseException):
            raise answer
        return list(answer)


async def test_a_sweep_logs_counts_and_a_failure_by_its_type(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger=worker.log.name)
    await worker.sweep(Logins(["t_abcdefghij_run_" + "a" * 32, "t_abcdefghij_run_" + "b" * 32]))
    await worker.sweep(Logins([]))
    await worker.sweep(Logins(OSError("down")))
    await worker.sweep(Logins(asyncpg.PostgresError("secret detail")))
    messages = [
        (r.getMessage(), getattr(r, "count", None), getattr(r, "error", None)) for r in caplog.records
    ]
    assert messages == [
        ("run logins swept", 2, None),
        ("run login sweep failed", None, "OSError"),
        ("run login sweep failed", None, "PostgresError"),
    ]
    assert "secret detail" not in caplog.text


async def test_the_sweep_runs_again_and_again() -> None:
    logins = Logins([], [], [])
    task = asyncio.create_task(worker.sweep_forever(logins, every_s=0))
    while logins.answers:  # type: ignore[attr-defined]
        await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

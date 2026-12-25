"""Jobs for the Bridge Agent's own database reader (Go) on a real server, for every engine's tests (P5-T5b, ADR-0177).

The agent's side is one Go test (``bridge_agent/internal/database/server_test.go``) that does the jobs a folder holds
and leaves there what each brought."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import cache
from pathlib import Path
from typing import Any

import pytest
from google.protobuf import json_format

from dcs_connector_sdk.types import StreamDescriptor
from dcs_contracts.bridge.v1 import bridge_pb2 as pb

AGENT = Path(__file__).parents[2] / "bridge_agent"
KINDS = {
    pb.CURSOR_KIND_UNSPECIFIED: None,
    pb.CURSOR_KIND_INTEGER: "integer",
    pb.CURSOR_KIND_NUMBER: "number",
    pb.CURSOR_KIND_DATETIME: "datetime",
    pb.CURSOR_KIND_STRING: "string",
}


@cache
def reader() -> Path:
    """The agent's test of a real server, built once."""
    go = shutil.which("go")
    if go is None:
        assert "CI" not in os.environ, "CI's job installs Go"
        pytest.skip("Go is not installed")
    out = AGENT.parent / ".tools" / "bridge" / "database.test"
    made = subprocess.run(  # noqa: S603 - our own program
        [go, "test", "-c", "-tags", "integration", "-o", str(out), "./internal/database"],
        cwd=AGENT,
        env={**os.environ, "GOTOOLCHAIN": "local"},
        capture_output=True,
        text=True,
        timeout=600,
    )
    assert made.returncode == 0, made.stdout[-3000:] + made.stderr[-3000:]
    return out


@dataclass(frozen=True)
class Answer:
    end: pb.JobFinished
    parts: list[bytes]
    why: str = ""  # it failed, in the agent's own words

    @property
    def rows(self) -> list[dict[str, Any]]:
        return [json.loads(line) for part in self.parts for line in part.decode().splitlines()]

    @property
    def said(self) -> str:
        reason: str = pb.JobReason.Name(self.end.reason)
        return reason.removeprefix("JOB_REASON_").lower()


@dataclass(frozen=True)
class Offer:
    """A database as its owner gives it to the agent."""

    engine: pb.DatabaseEngine
    host: str
    port: int | None  # None: the usual one, or the instance's
    database: str
    user: str
    password: str
    schema: str = ""
    old: bool = False  # Oracle's: read it as a server of before release 12 is

    def typed(self) -> dict[str, str]:
        return {
            "engine": str(self.engine),
            "computer": self.host,
            "port": "" if self.port is None else str(self.port),
            "database": self.database,
            "schema": self.schema,
            "user": self.user,
            "password": self.password,
        }


@dataclass(frozen=True)
class DataSource:
    """A data source of this computer's, read through its ODBC driver (ADR-0189)."""

    name: str
    user: str
    password: str
    old: bool = False

    def typed(self) -> dict[str, str]:
        return {"source": f"64:{self.name}", "user": self.user, "password": self.password}


def ask(
    offer: Offer | DataSource,
    folder: Path,
    jobs: Mapping[str, pb.DiscoverTables | pb.ReadTable],
    state: str = "READY",
    environment: Mapping[str, str] | None = None,
    meanwhile: Callable[[], None] | None = None,
) -> dict[str, Answer]:
    """What the agent brings for each job, all in one go of its test. ``state``: how it finds the database first.
    ``meanwhile``: what is done, of one job, after its first page and before its second."""
    folder.mkdir()
    for name, spec in jobs.items():
        job = pb.Job(job_id=str(uuid.uuid4()), attempt=1, resource_id=str(uuid.uuid4()))
        job.deadline.FromDatetime(datetime.now(UTC) + timedelta(hours=1))
        if isinstance(spec, pb.DiscoverTables):
            job.discover_tables.CopyFrom(spec)
        else:
            job.read_table.CopyFrom(spec)
        (folder / f"{name}.job.json").write_text(json_format.MessageToJson(job), encoding="utf-8")
    given = {
        "Offer": offer.typed(),
        "Folder": str(folder),
        "State": f"RESOURCE_STATE_{state}",
        "Old": offer.old,
        "Pauses": meanwhile is not None,
    }
    with subprocess.Popen(  # noqa: S603 - built above
        [str(reader()), "-test.run", "TestJobsOnARealServer", "-test.v"],
        cwd=AGENT / "internal" / "database",
        env={**os.environ, "DCS_TEST_DATABASE": json.dumps(given), **(environment or {})},
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    ) as agent:
        try:
            if meanwhile is not None:
                (name,) = jobs
                until = time.monotonic() + 60
                while not (paused := (folder / f"{name}.paused").exists()) and agent.poll() is None:
                    assert time.monotonic() < until, "the agent read no page"
                    time.sleep(0.05)
                if paused:
                    meanwhile()
                    (folder / f"{name}.go-on").touch()
            said, _ = agent.communicate(timeout=120)
        finally:
            agent.kill()
    assert agent.returncode == 0, said[-9000:]
    assert offer.password not in said
    assert meanwhile is None or paused, "the agent asked for one page only"
    answers = {}
    for name in jobs:
        end = json_format.Parse((folder / f"{name}.end.json").read_text(encoding="utf-8"), pb.JobFinished())
        parts = sorted(folder.glob(f"{name}.*.part"), key=lambda p: int(p.suffixes[-2][1:]))
        why = folder / f"{name}.why"
        answers[name] = Answer(
            end, [p.read_bytes() for p in parts], why.read_text(encoding="utf-8") if why.exists() else ""
        )
    return answers


def table(name: str, *key: str, namespace: str = "", **more: Any) -> pb.ReadTable:
    spec = pb.ReadTable(table=pb.TableRef(namespace=namespace, name=name), key=key)
    spec.limits.page_rows = more.pop("page_rows", 50_000)
    spec.limits.max_rows = more.pop("max_rows", 10_000_000)
    spec.limits.max_value_bytes = more.pop("max_value_bytes", 1 << 20)
    spec.limits.statement_timeout.FromSeconds(more.pop("statement_timeout_s", 60))
    spec.limits.lock_timeout.FromSeconds(5)
    for field, value in more.items():
        if isinstance(value, list):
            getattr(spec, field).extend(value)
        elif isinstance(value, pb.Value):
            getattr(spec, field).CopyFrom(value)
        else:
            setattr(spec, field, value)
    return spec


def discover(max_tables: int = 5000) -> pb.DiscoverTables:
    spec = pb.DiscoverTables(max_tables=max_tables)
    spec.statement_timeout.FromSeconds(60)
    return spec


def same_table(found: pb.FoundTable, stream: StreamDescriptor) -> None:
    """A table as the agent found it is as DCS's own connector does, but for how its columns' types are written."""
    at = (stream.namespace, stream.table)
    assert (found.table.namespace or None, found.table.name) == at
    assert tuple(found.primary_key) == stream.primary_key, at
    assert found.is_view == (stream.kind == "view"), at
    assert (found.estimated_rows if found.HasField("estimated_rows") else None) == stream.estimated_rows, at
    assert [c.name for c in found.columns] == [c.name for c in stream.columns], at
    assert [c.nullable for c in found.columns] == [c.nullable for c in stream.columns], at
    assert [
        (
            tuple(f.columns),
            f.referred_table.namespace or None,
            f.referred_table.name,
            tuple(f.referred_columns),
        )
        for f in found.foreign_keys
    ] == [
        (f.columns, f.referred_namespace, f.referred_table, f.referred_columns) for f in stream.foreign_keys
    ]


def same_rows(ours: list[dict[str, Any]], theirs: list[dict[str, Any]], at: object) -> None:
    """Value by value, with each value's type: 1 is not true, nor "1"."""
    assert len(ours) == len(theirs), (at, len(ours), len(theirs))
    for mine, his in zip(ours, theirs, strict=True):
        assert {k: (type(v), v) for k, v in mine.items()} == {k: (type(v), v) for k, v in his.items()}, at

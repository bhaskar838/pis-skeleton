"""Unit tests for the ingest worker (no Docker): landing helpers and worker wiring."""

from __future__ import annotations

import io

from parse_worker.landing import landing_key, read_exact


class TrickleBody:
    """A streaming body that returns at most ``step`` bytes per read, like a slow socket."""

    def __init__(self, data: bytes, step: int) -> None:
        self._buf = io.BytesIO(data)
        self._step = step

    def read(self, amt: int) -> bytes:
        return self._buf.read(min(amt, self._step))


def test_read_exact_fills_whole_parts_from_short_reads() -> None:
    body = TrickleBody(b"abcdefghij", step=3)
    assert read_exact(body, 4) == b"abcd"
    assert read_exact(body, 4) == b"efgh"
    assert read_exact(body, 4) == b"ij"
    assert read_exact(body, 4) == b""


def test_landing_keys_hold_ids_only() -> None:
    key = landing_key("t_abcdefghij", "src-1", "up-1")
    assert key == "tenants/t_abcdefghij/landing/src-1/up-1"


def test_worker_registers_every_ingest_activity_and_workflow() -> None:
    from temporalio import activity

    from control_api.settings import ControlSettings
    from parse_worker.worker import build_activities
    from parse_worker.workflows.ingest import WORKFLOWS

    # Builds clients and connects to nothing; explicit keys keep boto3 away from any local AWS profile.
    settings = ControlSettings(env="ci", s3_access_key="unit", s3_secret_key="unit")
    acts = build_activities(settings)
    names = sorted(activity._Definition.must_from_callable(a).name for a in acts)
    assert names == [
        "ingest.begin",
        "ingest.finish",
        "ingest.land",
        "ingest.parse",
        "ingest.route",
        "ingest.scan",
        "ingest.sniff",
        "ingest.stuck_uploads",
        "ingest.sweep_stale_uploads",
    ]
    assert [w.__temporal_workflow_definition.name for w in WORKFLOWS] == [  # type: ignore[attr-defined]
        "IngestFileWorkflow",
        "IngestSweepWorkflow",
    ]


async def test_route_gives_empty_encrypted_and_corrupt_files_their_own_reasons() -> None:
    from typing import Any

    from dcs_contracts.workflows import IngestFileInput
    from parse_worker.contracts import RouteInput, RouteResult, SniffResult
    from parse_worker.pipeline import PipelineActivities

    db: Any = None  # routing reads nothing from the database
    pipe = PipelineActivities(db)
    inp = IngestFileInput("up", "org", "t_abcdefghij", "src", "run")

    async def reason(fmt: str, *flags: str) -> str | None:
        result: RouteResult = await pipe.route(
            RouteInput(inp, SniffResult(fmt, "x", None, None, list(flags)))
        )
        assert result.parser is None
        return result.reason

    assert await reason("empty") == "EMPTY_FILE"
    assert await reason("xlsx", "encrypted") == "ENCRYPTED_FILE"
    assert await reason("zip", "corrupt") == "CORRUPT_FILE"
    assert await reason("xlsx", "macros") == "UNSUPPORTED_FORMAT"  # no parser is registered before P1-T4a
    assert await reason("text") == "UNSUPPORTED_FORMAT"


async def test_route_picks_the_registered_parser_unless_the_file_is_unreadable() -> None:
    from typing import Any

    from dcs_contracts.workflows import IngestFileInput
    from parse_worker.contracts import RouteInput, RouteResult, SniffResult
    from parse_worker.formats import Registry
    from parse_worker.pipeline import PipelineActivities
    from parse_worker.testing import FakeParser

    db: Any = None
    pipe = PipelineActivities(db, registry=Registry([FakeParser(name="sheets", formats=frozenset({"xlsx"}))]))
    inp = IngestFileInput("up", "org", "t_abcdefghij", "src", "run")

    async def route(fmt: str, *flags: str) -> RouteResult:
        out: RouteResult = await pipe.route(
            RouteInput(inp, SniffResult(fmt, "x", ".xlsx", None, list(flags)))
        )
        return out

    assert await route("xlsx") == RouteResult(parser="sheets")
    assert await route("xlsx", "macros") == RouteResult(parser="sheets")  # macros are never run, only read
    assert await route("xlsx", "encrypted") == RouteResult(parser=None, reason="ENCRYPTED_FILE")
    assert await route("xlsx", "corrupt") == RouteResult(parser=None, reason="CORRUPT_FILE")
    assert await route("ods") == RouteResult(parser=None, reason="UNSUPPORTED_FORMAT")


async def test_schedules_survive_a_worker_restart() -> None:
    from typing import Any

    import pytest
    from temporalio.client import ScheduleAlreadyRunningError
    from temporalio.service import RPCError, RPCStatusCode

    from parse_worker.worker import ensure_schedules

    class FakeClient:
        def __init__(self, error: Exception | None) -> None:
            self.error, self.created = error, 0

        async def create_schedule(self, *args: Any, **kwargs: Any) -> None:
            self.created += 1
            if self.error is not None:
                raise self.error

    first: Any = FakeClient(None)
    await ensure_schedules(first)
    assert first.created == 1
    await ensure_schedules(FakeClient(ScheduleAlreadyRunningError()))  # type: ignore[arg-type]  # second start
    await ensure_schedules(FakeClient(RPCError("schedule already exists", RPCStatusCode.ALREADY_EXISTS, b"")))  # type: ignore[arg-type]
    with pytest.raises(RPCError):
        await ensure_schedules(FakeClient(RPCError("unavailable", RPCStatusCode.UNAVAILABLE, b"")))  # type: ignore[arg-type]

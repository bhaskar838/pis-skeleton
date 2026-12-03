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
        "ingest.route",
        "ingest.stuck_uploads",
        "ingest.sweep_stale_uploads",
    ]
    assert [w.__temporal_workflow_definition.name for w in WORKFLOWS] == [  # type: ignore[attr-defined]
        "IngestFileWorkflow",
        "IngestSweepWorkflow",
    ]

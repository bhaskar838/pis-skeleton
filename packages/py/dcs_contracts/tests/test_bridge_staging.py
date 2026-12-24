"""Where a piece of a Bridge job's output is kept (ADR-0160): the relay (Go) writes there and the acquire worker reads
there, so both are tested against ``contracts/examples/bridge/staging.json``."""

from __future__ import annotations

import json
import uuid
from pathlib import Path

import pytest

from dcs_contracts.workflows import bridge_chunk_key, bridge_job_prefix

EXAMPLES = Path(__file__).parents[4] / "contracts/examples/bridge/staging.json"
KEYS = json.loads(EXAMPLES.read_text(encoding="utf-8"))["keys"]


@pytest.mark.parametrize("one", KEYS, ids=[k["key"].rsplit("/", 1)[1] for k in KEYS])
def test_a_piece_is_where_the_relay_puts_it(one: dict[str, object]) -> None:
    staging, tenant, job = str(one["staging_prefix"]), str(one["tenant_id"]), str(one["job_id"])
    key = bridge_chunk_key(staging, tenant, job, int(str(one["attempt"])), int(str(one["index"])))
    assert key == one["key"]
    assert key.startswith(bridge_job_prefix(staging, tenant, job))


def test_one_jobs_prefix_is_not_anothers() -> None:
    job = str(uuid.uuid4())
    assert bridge_job_prefix("staging/", "t_a", job).endswith(f"/{job}/")

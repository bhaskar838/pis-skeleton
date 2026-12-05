"""Phase 1 acceptance: "parsers run without network and as non-root (verified by test)" (P1-T3b, ADR-0013).

Starts the real image with the same isolation as docker-compose.yml (no network, uid 10001, read-only root, no
capabilities, no-new-privileges, memory/PID caps) and checks from inside: the server's self-check, then real jobs
sent over the real Unix socket by a client in the container. The probe parser reports what the *job process* can
reach, because that is where hostile files are opened.

The image is built from this checkout (``infra/docker/python.Dockerfile``) unless ``DCS_TEST_SANDBOX_IMAGE`` names
one that is already built (CI's image job).
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from testcontainers.core.container import DockerContainer

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[3]
SOCKET = "/run/dcs-parse/sandbox.sock"
JOB_MEMORY_MB = 1024

CLIENT = """
import asyncio, json, pathlib, sys, tempfile
import pyarrow.parquet as pq
from parse_worker.contracts import SniffResult
from parse_worker.sandbox_client import SandboxClient, unix_socket

async def chunks(data):
    yield data

async def main():
    client = SandboxClient(unix_socket("/run/dcs-parse/sandbox.sock"), timeout=120)
    data = "alpha\\nbeta\\n".encode()
    out = {"selfcheck": await client.selfcheck()}
    for n, parser in enumerate(sys.argv[1:]):
        with tempfile.TemporaryDirectory() as tmp:
            result = await client.parse(parser, SniffResult("text", "text/plain", ".txt"), len(data), chunks(data),
                                        pathlib.Path(tmp))
            rows = [r for ds in result.datasets for r in pq.read_table(pathlib.Path(tmp, ds.dataset)).to_pylist()]
            out[f"{n}:{parser}"] = {"ok": result.ok, "reason": result.reason, "detail": result.detail, "rows": rows}
    print(json.dumps(out))

asyncio.run(main())
"""


@pytest.fixture(scope="module")
def image() -> str:
    tag = os.environ.get("DCS_TEST_SANDBOX_IMAGE")
    if tag:
        return tag
    tag = "dcs-pis/python:sandbox-test"
    subprocess.run(  # noqa: S603 - fixed arguments
        ["docker", "build", "-q", "-f", "infra/docker/python.Dockerfile", "-t", tag, "."],  # noqa: S607
        cwd=ROOT,
        check=True,
        timeout=1800,
        capture_output=True,
    )
    return tag


@pytest.fixture(scope="module")
def sandbox(image: str) -> Iterator[DockerContainer]:
    container = (
        DockerContainer(image)
        .with_command(["python", "-m", "parse_sandbox"])
        .with_env("DCS_SANDBOX_REGISTRY", "parse_sandbox.testing:registry")
        .with_env("DCS_SANDBOX_JOB_TIMEOUT_S", "60")
        .with_env("DCS_SANDBOX_JOB_MEMORY_MB", str(JOB_MEMORY_MB))
        .with_kwargs(
            user="10001:10001",
            network_mode="none",
            read_only=True,
            cap_drop=["ALL"],
            security_opt=["no-new-privileges:true"],
            mem_limit="2g",
            pids_limit=256,
        )
    )
    # testcontainers passes tmpfs itself; the values are mount options.
    container.tmpfs.update(
        {
            "/tmp": "size=64m",  # noqa: S108 - a tmpfs mount inside the container
            "/scratch": "size=256m,uid=10001,gid=10001,mode=0700",
            "/run/dcs-parse": "size=1m,uid=10001,gid=10001,mode=0770",
        }
    )
    container.start()
    try:
        deadline = time.monotonic() + 60
        while container.exec(["test", "-S", SOCKET]).exit_code != 0:
            if time.monotonic() > deadline:
                raise TimeoutError(container.get_logs()[0].decode(errors="replace")[-2000:])
            time.sleep(0.5)
        yield container
    finally:
        container.stop()


def run_json(container: DockerContainer, command: list[str]) -> Any:
    result = container.exec(command)
    text = result.output.decode(errors="replace")
    assert result.exit_code == 0, text[-2000:]
    return json.loads(text.strip().splitlines()[-1])


def test_the_sandbox_reports_itself_isolated(sandbox: DockerContainer) -> None:
    facts = run_json(sandbox, ["python", "-m", "parse_sandbox.selfcheck"])
    assert facts["uid"] == 10001 and facts["gid"] == 10001
    assert facts["cap_eff"] == 0 and facts["no_new_privs"] is True
    assert facts["interfaces"] == ["lo"]
    assert facts["outbound"] is False and facts["dns"] is False
    assert facts["root_writable"] is False and facts["scratch_writable"] is True
    assert facts["isolated"] is True


def test_jobs_run_isolated_and_limited_and_a_bad_file_harms_no_other(sandbox: DockerContainer) -> None:
    parsers = ["lines", "probe", "hog", "crash", "buggy", "fail", "lines", "environment"]
    out = run_json(sandbox, ["python", "-c", CLIENT, *parsers])

    assert out["selfcheck"]["isolated"] is True  # what parse-worker checks before its first job
    assert out["0:lines"]["ok"] is True
    assert [r["line"] for r in out["0:lines"]["rows"]] == ["alpha", "beta"]
    assert [r["__dcs_row_number"] for r in out["0:lines"]["rows"]] == [1, 2]

    probe = {r["fact"]: json.loads(r["value"]) for r in out["1:probe"]["rows"]}
    assert probe["uid"] == 10001 and probe["cap_eff"] == 0 and probe["no_new_privs"] is True
    assert probe["interfaces"] == ["lo"] and probe["outbound"] is False and probe["dns"] is False
    assert probe["root_writable"] is False
    assert probe["address_space_limit"] == JOB_MEMORY_MB * 1024 * 1024
    assert probe["isolated"] is True

    assert (out["2:hog"]["reason"], out["2:hog"]["detail"]) == ("PARSE_FAILED", "memory limit reached")
    assert out["3:crash"]["detail"] == "the parser process ended with code 7"
    assert (out["4:buggy"]["reason"], out["4:buggy"]["detail"]) == ("PARSE_FAILED", "ValueError")
    assert out["5:fail"]["reason"] == "CORRUPT_FILE"
    assert out["6:lines"]["ok"] is True  # the sandbox kept serving
    env = {r["fact"]: json.loads(r["value"]) for r in out["7:environment"]["rows"]}
    assert env["open_files"] == 256 and env["tmp_in_job"] is True and env["home_is_tmp"] is True
    assert set(env["names"]) <= {"PATH", "LANG", "LC_ALL", "TZ", "TMPDIR", "HOME"}

    leftovers = sandbox.exec(["python", "-c", "import os; print(len(os.listdir('/scratch')))"])
    assert leftovers.output.decode().strip() == "0"

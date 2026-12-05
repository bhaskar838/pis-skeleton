"""The parse-docs image (P1-T7a, plan D3, ADR-0028): Docling, Tesseract and LibreOffice on the corpus, and the
documents parser behind the sandbox's isolation.

1. **Corpus snapshots.** Every file in ``tests/corpus`` is sniffed, routed and parsed inside the image (no network),
   and compared with ``<file>.json``. ``DCS_UPDATE_GOLDEN=1`` rewrites the snapshots (review the diff).
2. **Isolated sandbox.** The image runs as the ``parse-docs`` compose service does (no network, uid 10001, read-only
   root, no capabilities, memory/PID caps, the same job limits) and documents go through the real Unix socket: a
   PDF through the layout and table models, a scanned page through Tesseract, a legacy ``.doc`` through LibreOffice.

The image is built from this checkout unless ``DCS_TEST_DOCS_IMAGE`` names one that is already built.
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
CORPUS = Path(__file__).resolve().parent / "corpus"
FILES = sorted(p.name for p in CORPUS.iterdir() if p.suffix != ".json")
SOCKET = "/run/dcs-parse/sandbox.sock"
NL = "\n"

CLIENT = """
import asyncio, json, pathlib, sys, tempfile
import pyarrow.parquet as pq
from parse_worker.sandbox_client import SandboxClient, unix_socket
from parse_worker.sniff import FileSource, extension_of, sniff

async def chunks(data):
    yield data

async def main():
    client = SandboxClient(unix_socket("/run/dcs-parse/sandbox.sock"), timeout=600)
    out = {"selfcheck": await client.selfcheck()}
    for name in sys.argv[1:]:
        path = pathlib.Path("/corpus", name)
        data = path.read_bytes()
        sniffed = sniff(FileSource(path), extension_of(name))
        with tempfile.TemporaryDirectory() as tmp:
            result = await client.parse("documents", sniffed, len(data), chunks(data), pathlib.Path(tmp))
            tables = {ds.name: pq.read_table(pathlib.Path(tmp, ds.dataset)).to_pylist() for ds in result.datasets}
            out[name] = {"ok": result.ok, "reason": result.reason, "detail": result.detail, "tables": tables}
    print(json.dumps(out, ensure_ascii=False))

asyncio.run(main())
"""


@pytest.fixture(scope="module")
def image() -> str:
    tag = os.environ.get("DCS_TEST_DOCS_IMAGE")
    if tag:
        return tag
    tag = "dcs-pis/parse-docs:test"
    subprocess.run(  # noqa: S603 - fixed arguments
        ["docker", "build", "-q", "-f", "infra/docker/parse-docs.Dockerfile", "-t", tag, "."],  # noqa: S607
        cwd=ROOT,
        check=True,
        timeout=3600,
        capture_output=True,
    )
    return tag


@pytest.fixture(scope="module")
def snapshots(image: str) -> dict[str, Any]:
    """The whole corpus in one container run: the models load once."""
    result = subprocess.run(  # noqa: S603 - fixed arguments
        [  # noqa: S607
            "docker",
            "run",
            "--rm",
            "--network",
            "none",
            "--read-only",
            "--tmpfs",
            "/tmp:size=512m",  # noqa: S108 - a tmpfs inside the container
            "-v",
            f"{CORPUS}:/corpus:ro",
            image,
            "python",
            "-m",
            "parse_docs.testing",
            *(f"/corpus/{name}" for name in FILES),
        ],
        check=True,
        timeout=1800,
        capture_output=True,
        env={**os.environ, "MSYS_NO_PATHCONV": "1"},
    )
    parsed: dict[str, Any] = json.loads(result.stdout.decode("utf-8").strip().splitlines()[-1])
    return parsed


@pytest.mark.parametrize("name", FILES)
def test_corpus_snapshots(name: str, snapshots: dict[str, Any]) -> None:
    got = snapshots[name]
    golden = CORPUS / f"{name}.json"
    if os.environ.get("DCS_UPDATE_GOLDEN"):
        golden.write_text(json.dumps(got, ensure_ascii=False, indent=2) + NL, encoding="utf-8", newline=NL)
    assert got == json.loads(golden.read_text(encoding="utf-8"))


def test_the_corpus_covers_every_document_format_and_the_quarantine_reasons(
    snapshots: dict[str, Any],
) -> None:
    suffixes = {Path(name).suffix for name in FILES}
    assert suffixes >= {".pdf", ".docx", ".doc", ".rtf", ".odt", ".pptx", ".html"}
    assert snapshots["encrypted.pdf"]["reason"] == "ENCRYPTED_FILE"
    assert snapshots["truncated.pdf"]["reason"] == "CORRUPT_FILE"
    scanned = snapshots["scanned.pdf"][-1]
    assert (
        "4711" in scanned["rows"][0]["text"] and "धन्यवाद" in scanned["rows"][0]["text"]
    )  # Tesseract eng + hin


@pytest.fixture(scope="module")
def sandbox(image: str) -> Iterator[DockerContainer]:
    container = (
        DockerContainer(image)
        .with_env("DCS_SANDBOX_MAX_JOBS", "1")
        .with_env("DCS_SANDBOX_JOB_MEMORY_MB", "6144")
        .with_env("DCS_SANDBOX_JOB_OPEN_FILES", "1024")
        .with_env("DCS_SANDBOX_JOB_TIMEOUT_S", "600")
        .with_volume_mapping(str(CORPUS), "/corpus", "ro")
        .with_kwargs(
            user="10001:10001",
            network_mode="none",
            read_only=True,
            cap_drop=["ALL"],
            security_opt=["no-new-privileges:true"],
            mem_limit="4g",
            pids_limit=512,
        )
    )
    container.tmpfs.update(
        {
            "/tmp": "size=64m",  # noqa: S108 - a tmpfs mount inside the container
            "/scratch": "size=1g,uid=10001,gid=10001,mode=0700",
            "/run/dcs-parse": "size=1m,uid=10001,gid=10001,mode=0770",
        }
    )
    container.start()
    try:
        deadline = time.monotonic() + 120
        while container.exec(["test", "-S", SOCKET]).exit_code != 0:
            if time.monotonic() > deadline:
                raise TimeoutError(container.get_logs()[0].decode(errors="replace")[-2000:])
            time.sleep(0.5)
        yield container
    finally:
        container.stop()


def test_documents_parse_in_the_isolated_sandbox(sandbox: DockerContainer) -> None:
    result = sandbox.exec(
        ["python", "-c", CLIENT, "report.pdf", "scanned.pdf", "report.doc", "encrypted.pdf"]
    )
    output = result.output.decode("utf-8", errors="replace")
    assert result.exit_code == 0, output[-2000:]
    out = json.loads(output.strip().splitlines()[-1])

    facts = out["selfcheck"]
    assert facts["isolated"] is True and facts["uid"] == 10001 and facts["interfaces"] == ["lo"]
    assert out["report.pdf"]["ok"] is True, out["report.pdf"]
    assert list(out["report.pdf"]["tables"]) == ["page 1 table 1", "page 1 table 2", "text"]
    sales = out["report.pdf"]["tables"]["page 1 table 1"]
    assert sales[0]["Region"] == "North" and sales[0]["__dcs_source_locator"] == "page=1,table=1,row=2"
    assert sales[0]["__dcs_row_number"] == 1
    assert out["scanned.pdf"]["ok"] is True  # Tesseract ran inside the job's limits
    assert "4711" in out["scanned.pdf"]["tables"]["text"][0]["text"]
    assert out["report.doc"]["ok"] is True, out["report.doc"]  # LibreOffice ran inside the job's limits
    assert list(out["report.doc"]["tables"]) == ["table 1", "table 2", "text"]
    assert (out["encrypted.pdf"]["ok"], out["encrypted.pdf"]["reason"]) == (False, "ENCRYPTED_FILE")

    leftovers = sandbox.exec(["python", "-c", "import os; print(len(os.listdir('/scratch')))"])
    assert leftovers.output.decode().strip() == "0"

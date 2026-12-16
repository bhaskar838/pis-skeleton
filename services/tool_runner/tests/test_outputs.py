"""A finished run's ``/dcs/out`` (``tool_runner.outputs``, ADR-0088): only the result file and flat artifacts count,
nothing is extracted, and the result keeps the contract, the run, the tool, the outputs and the files."""

from __future__ import annotations

import hashlib
import io
import json
from typing import Any

import pytest

from tool_runner import outputs
from tool_runner.testing import out_tar, result_doc

RUN = "run_" + "a" * 32


def read(files: dict[str, bytes], **kwargs: Any) -> outputs.Out:
    return outputs.read_out(io.BytesIO(out_tar(files, **kwargs)))


def test_the_result_and_the_artifacts_facts() -> None:
    out = read({"result.json": b"{}", "artifacts/echo.csv": b"a,b\n1,2\n"})
    assert out.result == b"{}"
    assert out.artifacts == {"echo.csv": outputs.FileFact(8, hashlib.sha256(b"a,b\n1,2\n").hexdigest())}


def test_anything_else_is_ignored() -> None:
    out = read(
        {
            "notes.txt": b"x",  # not an artifact
            "artifacts/deep/x.csv": b"x",  # deeper than artifacts/
            "artifacts/.hidden": b"x",  # the file rule
            "/etc/passwd": b"x",  # outside out/
            "../escape.csv": b"x",
            "out/artifacts/a..b": b"x",
        },
        links={"artifacts/link.csv": "/etc/shadow", "result.json": "/etc/passwd"},
    )
    assert (out.result, out.artifacts) == (None, {})
    # what the contract test counts: regular files under out/ only, never links or paths outside it
    assert out.names == ["notes.txt", "artifacts/deep/x.csv", "artifacts/.hidden", "artifacts/a..b"]


def test_the_names_listed_are_capped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(outputs, "MAX_NAMES", 2)
    monkeypatch.setattr(outputs, "MAX_NAME", 5)
    out = read({"result.json": b"{}", "artifacts/a.csv": b"x", "artifacts/b.csv": b"x"})
    assert out.names == ["resul", "artif"] and out.result == b"{}" and len(out.artifacts) == 2


def test_a_result_file_too_large_is_unreadable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(outputs, "MAX_RESULT_BYTES", 4)
    with pytest.raises(outputs.Unreadable):
        read({"result.json": b"12345"})


@pytest.mark.parametrize("data", [b"not a tar at all" * 100, b""])
def test_not_a_tar_is_unreadable(data: bytes) -> None:
    with pytest.raises(outputs.Unreadable):
        outputs.read_out(io.BytesIO(data))


def check(result: bytes | None, artifacts: dict[str, outputs.FileFact] | None = None) -> str | None:
    out = outputs.Out(result, artifacts or {})
    doc, problem = outputs.result(out, run_id=RUN, tool_id="ref.echo", outputs=["narrative"])
    assert (doc is None) == (problem is not None)
    return problem


def test_a_result_that_keeps_the_contract() -> None:
    assert check(json.dumps(result_doc(RUN)).encode()) is None


@pytest.mark.parametrize(
    ("result", "problem"),
    [
        (None, "no_result"),
        (b"\xff\xfe", "invalid_result"),
        (b"{not json", "invalid_result"),
        (b"[" * 100_000, "invalid_result"),  # too deep for the parser
        (json.dumps(result_doc(RUN, status="great")).encode(), "invalid_result"),
        (json.dumps(result_doc("run_" + "b" * 32)).encode(), "invalid_result"),  # another run's
        (json.dumps(result_doc(RUN, tool_id="ref.other")).encode(), "invalid_result"),
    ],
)
def test_a_result_that_does_not(result: bytes | None, problem: str) -> None:
    assert check(result) == problem


def test_blocks_outside_the_manifests_outputs_are_refused() -> None:
    doc = result_doc(RUN)
    doc["insights"][0]["blocks"] = [{"type": "kpi", "label": "Rows", "value": 3, "unit": "count"}]
    assert check(json.dumps(doc).encode()) == "invalid_result"


def test_an_artifact_must_be_a_file_the_run_wrote() -> None:
    doc = result_doc(RUN, artifacts=[{"id": "csv", "kind": "csv", "file": "echo.csv"}])
    fact = outputs.FileFact(3, "0" * 64)
    assert check(json.dumps(doc).encode(), {"echo.csv": fact}) is None
    assert check(json.dumps(doc).encode(), {"other.csv": fact}) == "invalid_result"


def test_the_declared_files_are_read_again_from_the_start() -> None:
    tar = io.BytesIO(
        out_tar(
            {"result.json": b"{}", "artifacts/a.csv": b"a", "artifacts/b.csv": b"bb", "artifacts/c..d": b"x"}
        )
    )
    outputs.read_out(tar)  # leaves the position at the end
    got = {name: handle.read() for name, handle in outputs.artifact_files(tar, ["b.csv", "c..d", "z.csv"])}
    assert got == {"b.csv": b"bb"}  # declared and written; never a name the file rule refuses
    with pytest.raises(outputs.Unreadable):
        list(outputs.artifact_files(io.BytesIO(b"not a tar" * 100), ["a.csv"]))

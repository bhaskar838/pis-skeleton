"""Messy Data Corpus v1 (SPEC §14.5, P1-T13a): every fixture through Phase 1, against its snapshot and its manifest.

* ``fixtures/corpus/expected/<tenant>/<file>.bronze.json`` is what the pipeline made of the file (``harness.py``):
  a changed parser shows up as a diff there. ``DCS_UPDATE_GOLDEN=1`` rewrites the snapshots; review the diff.
* ``manifest.json`` says what should happen to each file: tables from which parser, a quarantine reason, a hand-over
  to another queue or an expanded archive. A snapshot that contradicts it fails even when rewritten.
* ``build.py`` regenerates the corpus byte for byte (zip containers by content).
"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import sqlite3
import sys
import zipfile
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
CORPUS = ROOT / "fixtures" / "corpus"
EXPECTED = CORPUS / "expected"
UPDATE = os.environ.get("DCS_UPDATE_GOLDEN") == "1"
TENANTS = (
    "a_northwind_fitness",
    "b_kesari_naturals",
    "c_arjun_traders",
    "d_brightpath_agency",
    "e_chaos_co",
    "f_lookalikes",
)


def _load(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(f"corpus_{name}", HERE / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses look their module up while the class is built
    spec.loader.exec_module(module)
    return module


build = _load("build")
harness = _load("harness")
MANIFEST: dict[str, Any] = json.loads((CORPUS / "manifest.json").read_text(encoding="utf-8"))
FILES: list[dict[str, Any]] = MANIFEST["files"]


def golden_path(entry: dict[str, Any]) -> Path:
    return EXPECTED / f"{entry['path']}.bronze.json"


def dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, indent=1) + "\n"


# ------------------------------------------------------------------------------------------------- manifest
def test_the_manifest_lists_every_file_and_only_those() -> None:
    on_disk = {
        p.relative_to(CORPUS).as_posix() for t in TENANTS for p in (CORPUS / t).iterdir() if p.is_file()
    }
    assert on_disk == {e["path"] for e in FILES}


def test_every_tenant_of_the_spec_is_there_with_described_files() -> None:
    assert {e["tenant"] for e in FILES} == set(TENANTS)
    assert len(FILES) >= 100  # P1-T13b's binary fixtures bring it to 120
    for e in FILES:
        assert e["about"] and e["edge_cases"], e["path"]
        assert e["expect"]["outcome"] in {"tables", "quarantined", "handed", "archive"}, e["path"]


def test_every_snapshot_belongs_to_a_file() -> None:
    snapshots = {p.relative_to(EXPECTED).as_posix() for p in EXPECTED.rglob("*.bronze.json")}
    assert snapshots == {golden_path(e).relative_to(EXPECTED).as_posix() for e in FILES}


# ------------------------------------------------------------------------------------------------- pipeline
def check_expectation(expect: dict[str, Any], seen: dict[str, Any]) -> None:
    assert seen["outcome"] == expect["outcome"], seen.get("reason")
    if expect["outcome"] == "tables":
        assert seen["route"]["parser"] == expect["parser"]
        assert len(seen["tables"]) == expect["tables"], [t["name"] for t in seen["tables"]]
    elif expect["outcome"] == "quarantined":
        assert seen["reason"] == expect["reason"], seen.get("detail")
    elif expect["outcome"] == "handed":
        assert (seen["route"]["parser"], seen["route"]["queue"]) == (expect["parser"], expect["queue"])


def tools_missing(parser: str | None) -> str | None:
    """Why a parser's external programs cannot run here (CI and the build server install them), or None."""
    if parser == "access":
        from parse_worker.formats.access import tools_available

        return None if tools_available() else "mdbtools is not installed here"
    return None


@pytest.mark.parametrize("entry", FILES, ids=[e["path"] for e in FILES])
def test_the_pipeline_matches_the_snapshot_and_the_manifest(entry: dict[str, Any]) -> None:
    if missing := tools_missing(entry["expect"].get("parser")):
        pytest.skip(missing)
    seen = harness.observe(CORPUS / entry["path"])
    golden = golden_path(entry)
    if UPDATE:
        golden.parent.mkdir(parents=True, exist_ok=True)
        golden.write_text(dumps(seen), encoding="utf-8", newline="\n")
    assert golden.exists(), f"no snapshot yet: run with DCS_UPDATE_GOLDEN=1 and review {golden.name}"
    assert dumps(seen) == golden.read_text(encoding="utf-8")
    check_expectation(entry["expect"], seen)


HEADER_TARGET = 0.95  # SPEC §13, Phase 1 tests: header detection accuracy ≥ 95 % on the corpus (P1-T14)


def found_headers(seen: dict[str, Any]) -> list[list[str]]:
    """The header cells of every table a snapshot holds: the file's, an e-mail's own, members', a PDF's."""
    found = [t["original_columns"] for t in seen.get("tables", [])]
    found += [t["original_columns"] for t in seen.get("root", {}).get("tables", [])]
    for member in seen.get("members", []):
        found += [t["original_columns"] for t in member.get("tables", [])]
    if isinstance(seen.get("parse_docs"), list):
        found += [t["original_columns"] for t in seen["parse_docs"]]
    return found


def test_header_detection_meets_the_spec_target() -> None:
    """Each table's true header (the manifest's ground truth) must be found as a table's header cells. Reads the
    snapshots, which the pipeline test above holds to the code."""
    total, misses = 0, []
    for e in FILES:
        if not e["headers"]:
            continue
        found = found_headers(json.loads(golden_path(e).read_text(encoding="utf-8")))
        for truth in e["headers"]:
            total += 1
            if truth not in found:
                misses.append(f"{e['path']}: {truth[:6]}")
    assert total >= 90  # P1-T13's corpus: 93 tables with a known header
    assert (total - len(misses)) / total >= HEADER_TARGET, misses


# ------------------------------------------------------------------------------------------------ generator
def zip_contents(data: bytes) -> list[tuple[str, tuple[int, ...], Any]]:
    """A zip container by what it holds (names, times, contents; inner zips likewise), not by compressed bytes,
    which differ between zlib builds."""
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        out = []
        for info in z.infolist():
            if info.flag_bits & 0x1:  # encrypted: unreadable, so compared by what the entry declares
                out.append((info.filename, info.date_time, (info.CRC, info.file_size, info.compress_size)))
                continue
            content = z.read(info.filename)
            out.append((info.filename, info.date_time, zip_contents(content) if is_zip(content) else content))
        return out


def is_zip(data: bytes) -> bool:
    return data[:4] == b"PK\x03\x04" and zipfile.is_zipfile(io.BytesIO(data))


SQLITE = b"SQLite format 3\x00"


def sqlite_contents(path: Path) -> list[str]:
    """A SQLite database by its SQL dump: the file's header records the library version that wrote it."""
    con = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    try:
        return list(con.iterdump())
    finally:
        con.close()


def test_the_generator_rebuilds_the_corpus(tmp_path: Path) -> None:
    entries = build.build(tmp_path)
    assert build.manifest_json(entries) == (CORPUS / "manifest.json").read_text(encoding="utf-8")
    for e in entries:
        if not e.reproducible:  # drawn with the machine's fonts, or written by another tool (built_by)
            continue
        made, kept = (tmp_path / e.path).read_bytes(), (CORPUS / e.path).read_bytes()
        if made != kept and is_zip(kept):
            assert zip_contents(made) == zip_contents(kept), e.path
        elif made != kept and kept.startswith(SQLITE):
            assert sqlite_contents(tmp_path / e.path) == sqlite_contents(CORPUS / e.path), e.path
        else:
            assert made == kept, e.path


def test_files_other_tools_write_name_their_script() -> None:
    for e in FILES:
        if e["built_by"] is not None:
            assert not e["reproducible"] and (ROOT / e["built_by"]).is_file(), e["path"]

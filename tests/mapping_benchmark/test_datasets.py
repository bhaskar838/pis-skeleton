"""The mapping benchmark's inputs (P2-T4a): each corpus table's profile snapshot, and a label for every table.

A changed parser or profiler shows up as a diff in ``fixtures/corpus/expected/<file>.mapping.json``.
``DCS_UPDATE_GOLDEN=1`` rewrites the snapshots; review the diff.
"""

from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from dcs_cbm.entities import CBM

UPDATE = os.environ.get("DCS_UPDATE_GOLDEN") == "1"


def _load() -> ModuleType:
    name = "mapping_benchmark_datasets"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name("datasets.py"))
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return sys.modules[name]


bench = _load()
FILES: list[dict[str, Any]] = bench.with_tables()


def tools_missing(parser: str | None) -> str | None:
    """Why a parser's external programs cannot run here (CI and the build server install them), or None."""
    if parser == "access":
        from parse_worker.formats.access import tools_available

        return None if tools_available() else "mdbtools is not installed here"
    return None


@pytest.mark.parametrize("entry", FILES, ids=[e["path"] for e in FILES])
def test_the_snapshot_matches_the_profiler(entry: dict[str, Any]) -> None:
    if missing := tools_missing(entry["expect"].get("parser")):
        pytest.skip(missing)
    seen = bench.dumps(bench.build(entry))
    path = bench.snapshot_path(entry)
    if UPDATE:
        path.write_text(seen, encoding="utf-8", newline="\n")
    assert path.exists(), f"no snapshot yet: run with DCS_UPDATE_GOLDEN=1 and review {path.name}"
    assert seen == path.read_text(encoding="utf-8")


def test_every_table_has_a_label_and_every_label_a_table() -> None:
    assert set(bench.labels()) == set(bench.datasets())


def test_labels_name_cbm_entities() -> None:
    known = set(CBM.tables)
    for key, label in bench.labels().items():
        assert set(label) <= {"target", "children", "note", "fields"}, key
        assert set(label["target"]) <= known and set(label.get("children", [])) <= known, key
        assert len(set(label["target"])) == len(label["target"]), key

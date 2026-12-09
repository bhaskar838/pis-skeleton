"""Classification on the corpus (P2-T4a): what one row of each table is, against ``fixtures/corpus/labels.json``.

A table labelled with entities is right when the target is one of them. A table no CBM entity fits is right when
there is no target. The benchmark also counts the wrong answers at or above τ_auto: those would be accepted without
review if the rest of the spec held up. Twelve months of one export are twelve tables of one shape (a tenant's
headers), so top-1 is counted per table and per shape.

It measures the rules alone and the rules with the embedding model's similarity (P2-T4b, ADR-0060), as the worker
runs them. The floors are what the classification reaches today. They may only rise: a change that lowers one must
say why (SPEC §13 sets top-1 ≥ 90 % for the whole mapping step, P2-T14).
"""

from __future__ import annotations

import importlib.util
import sys
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from control_api.config import SETTINGS_BY_KEY
from dcs_cbm.entities import CBM
from dcs_cbm.model import EntityDef
from mapping_worker import embeddings
from mapping_worker.classify import Classification, classify
from mapping_worker.facts import Dataset
from mapping_worker.similarity import EntityIndex

TAU_AUTO = SETTINGS_BY_KEY["fuel_lines.auto_accept_percent"].default / 100


@dataclass(frozen=True)
class Floors:
    top1: int  # of the 90 tables labelled with an entity
    shapes: int  # of the 68 shapes labelled with an entity
    confident_wrong: int  # the most wrong targets at or above τ_auto, over all 156 tables


RULES = Floors(top1=64, shapes=44, confident_wrong=5)
WITH_SIMILARITY = Floors(top1=69, shapes=49, confident_wrong=2)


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


@dataclass
class Report:
    labelled: int = 0
    top1: int = 0
    shapes: int = 0  # labelled shapes
    shapes_top1: int = 0
    unlabelled: int = 0
    no_target: int = 0
    misses: list[str] = field(default_factory=list)
    confident_wrong: list[str] = field(default_factory=list)


def shape(key: str, data: Dataset) -> tuple[str, tuple[str, ...]]:
    """The corpus tenant and the headers: one export's monthly files are one shape."""
    return key.split("/", 1)[0], tuple(c.name for c in data.columns)


def evaluate(
    found: Mapping[str, Classification],
    labels: Mapping[str, dict[str, Any]],
    shapes: Mapping[str, object] | None = None,
) -> Report:
    report = Report()
    counted: set[object] = set()
    for key, c in sorted(found.items()):
        wanted = labels[key]["target"]
        right = c.target in wanted if wanted else c.target is None
        if wanted:
            report.labelled += 1
            report.top1 += right
            one = shapes[key] if shapes else key
            if one not in counted:
                counted.add(one)
                report.shapes += 1
                report.shapes_top1 += right
        else:
            report.unlabelled += 1
            report.no_target += right
        if not right:
            line = f"{key}: wanted {wanted or 'none'}, got {c.target} at {c.confidence:.2f}"
            report.misses.append(line)
            if c.target is not None and c.confidence >= TAU_AUTO:
                report.confident_wrong.append(line)
    return report


@pytest.fixture(scope="module")
def entities() -> dict[str, EntityDef]:
    return {e.table: e for e in CBM.entities}


@pytest.fixture(scope="module")
def index(entities: dict[str, EntityDef]) -> EntityIndex:
    found = embeddings.default_dir()
    if not embeddings.present(found):
        pytest.fail(f"no embedding model in {found}: run `uv run python -m mapping_worker.embeddings`")
    return EntityIndex(embeddings.Embedder(found), entities)


@pytest.mark.parametrize("similar", [False, True], ids=["rules", "with-similarity"])
def test_classification_on_the_corpus(similar: bool, entities: dict[str, EntityDef], request: Any) -> None:
    index: EntityIndex | None = request.getfixturevalue("index") if similar else None
    tables = bench.datasets()
    found = {
        key: classify(data, entities, index.similarities(data) if index else None)
        for key, data in tables.items()
    }
    report = evaluate(found, bench.labels(), {key: shape(key, data) for key, data in tables.items()})
    floors = WITH_SIMILARITY if similar else RULES
    assert (report.labelled, report.shapes, report.unlabelled) == (
        90,
        68,
        66,
    )  # the corpus as labelled for P2-T4a
    assert report.top1 >= floors.top1, "\n".join(report.misses)
    assert report.shapes_top1 >= floors.shapes, "\n".join(report.misses)
    assert len(report.confident_wrong) <= floors.confident_wrong, "\n".join(report.confident_wrong)


def test_the_report_counts_right_and_wrong() -> None:
    def c(target: str | None, confidence: float) -> Classification:
        return Classification(target, (), confidence, {})

    labels: dict[str, dict[str, Any]] = {
        "a": {"target": ["order"]},
        "b": {"target": ["order"]},
        "c": {"target": []},
        "d": {"target": []},
    }
    found = {"a": c("order", 0.5), "b": c("invoice", TAU_AUTO), "c": c(None, 0.0), "d": c("party", 0.6)}
    report = evaluate(found, labels)
    assert (report.labelled, report.top1, report.unlabelled, report.no_target) == (2, 1, 2, 1)
    assert (report.shapes, report.shapes_top1) == (2, 1)
    one_shape = evaluate(found, labels, {"a": "s", "b": "s", "c": "t", "d": "u"})
    assert (one_shape.shapes, one_shape.shapes_top1) == (1, 1)  # a shape counts once, as its first table
    assert [m.split(":")[0] for m in report.misses] == ["b", "d"]
    assert report.confident_wrong == [report.misses[0]]

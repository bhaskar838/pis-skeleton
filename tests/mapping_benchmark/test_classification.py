"""Classification on the corpus (P2-T4a): what one row of each table is, against ``fixtures/corpus/labels.json``.

A table labelled with entities is right when the target is one of them. A table no CBM entity fits is right when
there is no target. The benchmark also counts the wrong answers at or above τ_auto: those would be accepted without
review if the rest of the spec held up.

The floors are what the classification reaches today. They may only rise: a change that lowers one must say why
(SPEC §13 sets top-1 ≥ 90 % for the whole mapping step, P2-T14).
"""

from __future__ import annotations

import importlib.util
import sys
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType
from typing import Any

from control_api.config import SETTINGS_BY_KEY
from dcs_cbm.entities import CBM
from mapping_worker.classify import Classification, classify

TAU_AUTO = SETTINGS_BY_KEY["fuel_lines.auto_accept_percent"].default / 100
TOP1_FLOOR = 48  # of the 90 tables labelled with an entity
CONFIDENT_WRONG_CEILING = 9  # wrong targets at or above τ_auto, over all 156 tables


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
    unlabelled: int = 0
    no_target: int = 0
    misses: list[str] = field(default_factory=list)
    confident_wrong: list[str] = field(default_factory=list)


def evaluate(found: Mapping[str, Classification], labels: Mapping[str, dict[str, Any]]) -> Report:
    report = Report()
    for key, c in sorted(found.items()):
        wanted = labels[key]["target"]
        right = c.target in wanted if wanted else c.target is None
        if wanted:
            report.labelled += 1
            report.top1 += right
        else:
            report.unlabelled += 1
            report.no_target += right
        if not right:
            line = f"{key}: wanted {wanted or 'none'}, got {c.target} at {c.confidence:.2f}"
            report.misses.append(line)
            if c.target is not None and c.confidence >= TAU_AUTO:
                report.confident_wrong.append(line)
    return report


def test_classification_on_the_corpus() -> None:
    entities = {e.table: e for e in CBM.entities}
    found = {key: classify(data, entities) for key, data in bench.datasets().items()}
    report = evaluate(found, bench.labels())
    assert report.labelled >= 85 and report.unlabelled >= 60  # the corpus as labelled for P2-T4a
    assert report.top1 >= TOP1_FLOOR, "\n".join(report.misses)
    assert len(report.confident_wrong) <= CONFIDENT_WRONG_CEILING, "\n".join(report.confident_wrong)


def test_the_report_counts_right_and_wrong() -> None:
    def c(target: str | None, confidence: float) -> Classification:
        return Classification(target, (), confidence, {})

    labels = {
        "a": {"target": ["order"]},
        "b": {"target": ["order"]},
        "c": {"target": []},
        "d": {"target": []},
    }
    found = {"a": c("order", 0.5), "b": c("invoice", TAU_AUTO), "c": c(None, 0.0), "d": c("party", 0.6)}
    report = evaluate(found, labels)
    assert (report.labelled, report.top1, report.unlabelled, report.no_target) == (2, 1, 2, 1)
    assert [m.split(":")[0] for m in report.misses] == ["b", "d"]
    assert report.confident_wrong == [report.misses[0]]

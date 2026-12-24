"""The confidence calibration, and the mapping step on the corpus with the model's recorded answers (P2-T4c).

**Calibration** (ADR-0061): ``mapping_worker/calibration.json`` is fitted here from each table shape's raw
confidence and whether its target was right (``fixtures/corpus/labels.json``): the rules alone, the rules with the
similarity, and, from the model's answers recorded by ``run_model.py``, the target when the model chose the
classifier's entity or another one (an answer that no candidate fits sets no target, so it fits no table). The test
fails when the shipped file is no longer what the corpus says: a changed classifier, label or recorded run.
``DCS_UPDATE_GOLDEN=1`` rewrites it; review the diff, as it moves what is accepted without review.

**The mapping step** is then replayed per shape as the worker runs it, without a model: a mapping template's
version for a shape one knows (P2-T10); for the others a wide sheet unpivoted, classified with the similarity and
the calibration, the rule draft, the recorded answer reconciled with it, the dry run and the decision at τ_auto's
default. A shape the model was not asked about (no rule draft, or the scanner stopped the prompt) goes on with the
rule draft. The floors are what the step reaches today; they may only rise, and no wrong target may be accepted
without review.

**Fields** (P2-T14): ``labels.json`` gives, for the first table of each labelled shape, the ``entity.field`` values a
person would accept for each column. The final spec of each shape (before review, whatever its status) is scored
against them. A predicted field is right when a column it reads lists it; a labelled column is recalled when a
field it lists reads it. References (``*_id``) are left out on both sides: the transform links them, and fields
that read no column (a constant currency) say nothing about the columns. F1 is the harmonic mean of the two over
the corpus; SPEC §13 asks for 0.85.

**Traps** (P2-T14, ADR-0080): the corpus's ``f_lookalikes`` tenant holds ten tables that look like another entity's
export (supplier bills laid out like a sales register, a staff list like contacts ...) or like one though no entity
is what a row is (a budget report). They are labelled and scored with the rest; a wrong target accepted without
review on any of them fails the test like any other.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import uuid
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from control_api.config import SETTINGS_BY_KEY
from dcs_cbm.model import EntityDef
from dcs_transform.loader import field_dictionary
from mapping_worker import calibration as calibrated
from mapping_worker import wide
from mapping_worker.calibration import AGREES, DIFFERS, RULES, SIMILARITY, Calibration, fit
from mapping_worker.classify import classify
from mapping_worker.facts import Dataset, Locale
from mapping_worker.prompting import NONE, reconcile
from mapping_worker.proposal import columns_read
from mapping_worker.rules import draft
from mapping_worker.similarity import EntityIndex
from mapping_worker.spec import Decision, choose, decide
from mapping_worker.templated import propose

UPDATE = os.environ.get("DCS_UPDATE_GOLDEN") == "1"
TAU_AUTO = SETTINGS_BY_KEY["fuel_lines.auto_accept_percent"].default / 100
MODEL, PROMPT = "zai.glm-5", "map_fields@v4"  # the recorded run the calibration is fitted on
TENANT = str(uuid.UUID(int=1))


@dataclass(frozen=True)
class Floors:
    top1: int  # of the 77 labelled shapes, the final target is right
    auto_right: int  # labelled shapes accepted without review, with the right target
    auto_wrong: int  # shapes accepted without review with a wrong target, or none fitting


STEP = Floors(top1=63, auto_right=7, auto_wrong=0)
FIELD_F1 = 0.778  # the final specs' fields against the labels (P2-T14; Tally's ledgers by a template, P5-T7b)
TEMPLATED = 7  # shapes a mapping template maps: three of Tally's, two registers, two customer lists
LABELLED_COLUMNS = 462  # columns of the labelled shapes that some CBM field holds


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


@dataclass(frozen=True)
class Corpus:
    tables: Mapping[str, Dataset]  # the first table of each shape
    labels: Mapping[str, dict[str, Any]]
    answers: Mapping[str, dict[str, Any]]  # the recorded run, by shape
    similarity: Mapping[str, Mapping[str, float]]
    entities: Mapping[str, EntityDef]

    def right(self, key: str, target: str | None) -> bool:
        wanted = self.labels[key]["target"]
        return target in wanted if wanted else target is None

    def answer(self, key: str) -> Mapping[str, Any] | None:
        value: Mapping[str, Any] | None = self.answers.get(key, {}).get("value")
        return value


@pytest.fixture(scope="module")
def corpus(entities: dict[str, EntityDef], index: EntityIndex) -> Corpus:
    tables = bench.shapes(bench.datasets())
    return Corpus(
        tables,
        bench.labels(),
        bench.model_run(MODEL, PROMPT)["answers"],
        {key: index.similarities(data) for key, data in tables.items()},
        entities,
    )


def outcomes(corpus: Corpus) -> Iterator[tuple[str, float, bool]]:
    """(table, raw confidence, right) per shape: what each calibration table is fitted on."""
    for key, data in corpus.tables.items():
        alone = classify(data, corpus.entities)
        if alone.target is not None:
            yield RULES, alone.raw_confidence, corpus.right(key, alone.target)
        both = classify(data, corpus.entities, corpus.similarity[key])
        if both.target is None:
            continue
        yield SIMILARITY, both.raw_confidence, corpus.right(key, both.target)
        answer = corpus.answer(key)
        if answer is None or answer["target_entity"] == NONE:
            continue
        chosen = str(answer["target_entity"])
        name = AGREES if chosen == both.target else DIFFERS
        yield name, both.raw_confidence, corpus.right(key, chosen)


def fitted(corpus: Corpus) -> Calibration:
    found: dict[str, list[tuple[float, bool]]] = {RULES: [], SIMILARITY: [], AGREES: [], DIFFERS: []}
    for name, raw, right in outcomes(corpus):
        found[name].append((raw, right))
    return Calibration({name: fit(pairs) for name, pairs in found.items()})


def shipped_path() -> Path:
    return Path(calibrated.__file__).with_name(calibrated.FILE)


def dumps(doc: Mapping[str, Any]) -> str:
    """The calibration as the shipped file holds it: one line per table."""
    tables = ",\n".join(f"  {json.dumps(name)}: {json.dumps(t)}" for name, t in doc["tables"].items())
    return f'{{\n "edges": {json.dumps(doc["edges"])},\n "tables": {{\n{tables}\n }}\n}}\n'


def test_the_shipped_calibration_is_the_corpus(corpus: Corpus) -> None:
    want = fitted(corpus).to_json()
    path = shipped_path()
    if UPDATE:
        path.write_text(dumps(want), encoding="utf-8")
    assert Calibration.load().to_json() == want, (
        f"the corpus fits another calibration: DCS_UPDATE_GOLDEN=1 {path}"
    )


@dataclass
class Step:
    labelled: int = 0
    top1: int = 0
    auto_right: int = 0
    auto_wrong: list[str] = field(default_factory=list)
    misses: list[str] = field(default_factory=list)
    templated: list[str] = field(default_factory=list)  # shapes a template mapped
    predicted: int = 0  # fields of the final specs that read a column
    right: int = 0  # of those, the ones a column they read lists
    columns: int = 0  # labelled columns
    recalled: int = 0  # of those, the ones a field they list reads

    @property
    def precision(self) -> float:
        return self.right / self.predicted if self.predicted else 0.0

    @property
    def recall(self) -> float:
        return self.recalled / self.columns if self.columns else 0.0

    @property
    def f1(self) -> float:
        p, r = self.precision, self.recall
        return round(2 * p * r / (p + r), 4) if p + r else 0.0


def fields_read(doc: Mapping[str, Any] | None) -> dict[str, frozenset[str]]:
    """``entity.field`` -> the columns it reads, for the fields of a spec that read any; references left out."""
    if doc is None:
        return {}
    groups = [(doc["target_entity"], doc["fields"])]
    groups += [(c, m["fields"]) for c, m in (doc.get("child_mappings") or {}).items()]
    found: dict[str, frozenset[str]] = {}
    for entity, fields in groups:
        for name, item in fields.items():
            read = columns_read(item["expr"])
            if read and not name.endswith("_id"):
                found[f"{entity}.{name}"] = read
    return found


def score(step: Step, doc: Mapping[str, Any] | None, labels: Mapping[str, list[str]]) -> None:
    predicted = fields_read(doc)
    step.predicted += len(predicted)
    step.right += sum(any(f in labels.get(c, ()) for c in read) for f, read in predicted.items())
    step.columns += len(labels)
    step.recalled += sum(
        any(f in accepted and column in predicted[f] for f in predicted)
        for column, accepted in labels.items()
    )


def replay(corpus: Corpus, shipped: Calibration) -> Step:
    step = Step()
    dictionary = field_dictionary()
    for key, table in corpus.tables.items():
        data = replace(table, dataset_id=str(uuid.uuid5(uuid.NAMESPACE_URL, key)))  # a registry id, as stored
        locale, _ = bench.locale(key)
        args: dict[str, Any] = {
            "version": 1,
            "threshold": TAU_AUTO,
            "tenant_id": TENANT,
            "entities": corpus.entities,
            "dictionary": dictionary,
        }
        known = propose(data, corpus.entities, locale)
        decision = None if known is None else decide(known, data, **args)
        if decision is not None:
            step.templated.append(f"{key}: {decision.proposal.proposer}")
        else:
            data = wide.unpivoted(data) or data  # a wide sheet is read as its unpivot (ADR-0066 §5)
            decision = guessed(corpus, shipped, key, data, locale, args)
        target = None if decision is None else str(decision.document["target_entity"])
        if "fields" in corpus.labels[key]:
            score(step, None if decision is None else decision.document, corpus.labels[key]["fields"])
        right = corpus.right(key, target)
        auto = decision is not None and decision.status == "AUTO_ACCEPTED"
        if corpus.labels[key]["target"]:
            step.labelled += 1
            step.top1 += right
            step.auto_right += auto and right
        line = f"{key}: wanted {corpus.labels[key]['target'] or 'none'}, got {target}"
        if auto and not right:
            step.auto_wrong.append(line)
        if not right:
            step.misses.append(line)
    return step


def guessed(
    corpus: Corpus, shipped: Calibration, key: str, data: Dataset, locale: Locale, args: dict[str, Any]
) -> Decision | None:
    """The rules' version, or the recorded answer's where it is a valid spec."""
    classification = classify(data, corpus.entities, corpus.similarity[key], shipped)
    rules = draft(classification, data, corpus.entities, locale)
    if rules is None:
        return None
    answer = corpus.answer(key)
    agreed, differed = shipped.with_model(classification.raw_confidence)
    proposal = (
        None
        if answer is None
        else reconcile(
            answer,
            rules,
            model=MODEL,
            prompt=PROMPT,
            dataset=data,
            entities=corpus.entities,
            locale=locale,
            agreed=agreed,
            differed=differed,
        )
    )
    return choose(proposal, rules, data, zone=locale.time_zone, **args)


def test_the_mapping_step_on_the_recorded_answers(corpus: Corpus) -> None:
    step = replay(corpus, Calibration.load())
    assert step.labelled == 77  # the corpus's labelled shapes, as test_classification counts them
    assert step.top1 >= STEP.top1, "\n".join(step.misses)
    assert step.auto_right >= STEP.auto_right
    assert len(step.auto_wrong) <= STEP.auto_wrong, "\n".join(step.auto_wrong)
    assert len(step.templated) >= TEMPLATED, "\n".join(step.templated)
    assert step.columns == LABELLED_COLUMNS
    assert step.f1 >= FIELD_F1, (
        f"field F1 {step.f1}: precision {step.right}/{step.predicted}, recall {step.recalled}/{step.columns}"
    )


def test_every_labelled_shape_has_its_fields(corpus: Corpus, entities: dict[str, EntityDef]) -> None:
    """The field labels name CBM fields, and never a reference, on the first table of each labelled shape."""
    known = {f"{e.table}.{f.name}" for e in entities.values() for f in e.fields}
    for key, table in corpus.tables.items():
        label = corpus.labels[key]
        assert ("fields" in label) == bool(label["target"]), key
        columns = {c.name for c in table.columns}
        for column, accepted in label.get("fields", {}).items():
            assert column in columns, f"{key}: no column {column!r}"
            assert accepted and set(accepted) <= known, f"{key}: {column}: {accepted}"
            assert not any(a.endswith("_id") for a in accepted), f"{key}: {column}: {accepted}"


def test_a_shape_counts_once() -> None:
    first = Dataset("a", "a", "s", "t", 1, 1, ())
    tables = {"t/2.csv :: x": first, "t/1.csv :: x": first, "u/1.csv :: x": first}
    assert list(bench.shapes(tables)) == ["t/1.csv :: x", "u/1.csv :: x"]

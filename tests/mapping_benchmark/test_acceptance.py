"""Phase 2's first acceptance criterion on the corpus (P2-T16, ADR-0081): every dataset with a CBM entity reaches
``ACCEPTED`` (on its own, or after a scripted review) and loads.

**The step's version first.** Each table is mapped as the worker maps it (a template, else the rules and the recorded
model answer of its shape, as `test_mapping_step` replays them). When its target is right and its dry run passes, it
counts as accepted without review (`AUTO_ACCEPTED`) or as proposed (a person accepts the draft as it is).

**Otherwise a scripted review.** What a person does in the Workbench, written down: a spec built from the table's
labels (each labelled column's first field among the records mapped, read as the rules read that field's type, and
the references between them), then the shape's entry in `review.json`: a target, fields, a source key, row filters.
Each entry says why. A few entries `wait`: the table cannot load until something this phase does not build (a
reference to a row of another dataset is entity resolution's, Phase 7), or until a person supplies what the file does
not say. An entry may name the rows it expects quarantined, when nothing in the rows tells them apart.

**Loads** means the dry run passes: the compiled spec's own queries over the dataset's first 1,000 Bronze rows, as a
load stages them, with its four assertions (values parse, keys unique, rows load, totals reconcile; ADR-0062). The
corpus's tables are smaller than that, so the dry run reads each one whole.

Tables whose label names no CBM entity (metadata, a parser's set-aside rows, files that say nothing of their rows)
cannot reach ``ACCEPTED``: a person rejects them, and they are counted apart.
"""

from __future__ import annotations

import importlib.util
import json
import sys
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from control_api.config import SETTINGS_BY_KEY
from dcs_cbm.model import MAPPABLE_COMMON, EntityDef, FieldType
from dcs_dsl import Expr, Literal, unparse
from dcs_transform import TransformError, compile_spec
from dcs_transform.dry_run import dry_run, sample
from dcs_transform.loader import field_dictionary
from dcs_transform.protect import Keys
from mapping_worker import wide
from mapping_worker.calibration import Calibration
from mapping_worker.classify import classify
from mapping_worker.facts import Dataset, Locale
from mapping_worker.prompting import reconcile
from mapping_worker.proposal import call, col, ref
from mapping_worker.rules import draft, source_key, value
from mapping_worker.similarity import EntityIndex
from mapping_worker.spec import Decision, choose, decide
from mapping_worker.templated import propose


def _load() -> ModuleType:
    name = "mapping_benchmark_datasets"  # the name test_mapping_step.py loads it under
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name("datasets.py"))
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return sys.modules[name]


bench = _load()
TAU_AUTO = SETTINGS_BY_KEY["fuel_lines.auto_accept_percent"].default / 100
MODEL, PROMPT = "zai.glm-5", "map_fields@v4"  # the recorded run test_mapping_step replays
TENANT = str(uuid.UUID(int=1))
REVIEW: dict[str, dict[str, Any]] = json.loads(
    (Path(__file__).parent / "review.json").read_text(encoding="utf-8")
)
KEYS = Keys(TENANT, *(bytes([i]) * 32 for i in range(1, 6)))  # employees' specs need the tenant's keys
REVIEWER = {"reviewed_by": "user:scripted-review", "reviewed_at": "2026-12-11T00:00:00Z"}

# Floors, which may only rise: of the 99 datasets with a CBM entity, those accepted without a person's edit.
# 3 without review and 37 as proposed on map_fields@v4 (P2-T14b, P2-T16); 41 where mdbtools reads Access's Parties
ACCEPTED_WITHOUT_EDIT = 40
DATASETS = 99


@dataclass(frozen=True)
class Bronze:
    columns: list[str]
    sample: Path


@dataclass
class Outcome:
    auto: list[str] = field(default_factory=list)  # accepted without review, dry run passed
    proposed: list[str] = field(default_factory=list)  # the draft accepted as it is
    reviewed: list[str] = field(default_factory=list)  # accepted after the scripted review
    waits: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    not_here: list[str] = field(default_factory=list)  # no Bronze: its parser's programs are not here
    used: set[str] = field(default_factory=set)  # review entries read
    docs: dict[str, dict[str, Any]] = field(default_factory=dict)  # each accepted version, by table


def bronze_of(work: Path, prefix: str = "") -> dict[str, Bronze]:
    """Each corpus table's Bronze sample, as the pipeline writes the Bronze (the corpus harness's hook), for the
    files under ``prefix`` (a corpus tenant's folder, say), into ``work``."""
    work.mkdir(parents=True, exist_ok=True)
    harness = bench.harness()
    found: dict[str, Bronze] = {}
    for entry in bench.with_tables():
        if not entry["path"].startswith(prefix):
            continue
        got: list[Bronze] = []

        def keep(datasets: list[Any], out: Path, got: list[Bronze] = got) -> None:
            for ds in datasets:
                dest = work / f"{uuid.uuid4().hex}.parquet"
                sample([out / ds.dataset / part.file for part in ds.parts], dest)
                got.append(Bronze(list(ds.columns), dest))

        harness.ON_BRONZE.append(keep)
        try:
            seen = harness.observe(bench.CORPUS / entry["path"])
        finally:
            harness.ON_BRONZE.remove(keep)
        found.update((key, b) for (key, _), b in zip(bench.table_keys(seen, entry["path"]), got, strict=True))
    return found


@pytest.fixture(scope="module")
def bronze(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Bronze]:
    """Every corpus table's Bronze sample."""
    return bronze_of(tmp_path_factory.mktemp("bronze"))


@pytest.fixture(scope="module")
def answers() -> dict[str, Any]:
    """The recorded model run's answers, by shape."""
    found: dict[str, Any] = bench.model_run(MODEL, PROMPT)["answers"]
    return found


def step(
    entities: Mapping[str, EntityDef],
    index: EntityIndex,
    answer: Mapping[str, Any] | None,
    data: Dataset,
    locale: Locale,
    args: dict[str, Any],
) -> tuple[Decision | None, Dataset]:
    """The worker's version: a template's, else the rules' or the shape's recorded answer (`test_mapping_step`)."""
    known = propose(data, entities, locale)
    if known is not None:
        return decide(known, data, **args), data
    data = wide.unpivoted(data) or data
    shipped = Calibration.load()
    classification = classify(data, entities, index.similarities(data), shipped)
    rules = draft(classification, data, entities, locale)
    if rules is None:
        return None, data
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
            entities=entities,
            locale=locale,
            agreed=agreed,
            differed=differed,
        )
    )
    return choose(proposal, rules, data, zone=locale.time_zone, **args), data


def reviewed(
    label: Mapping[str, Any],
    fields_label: Mapping[str, list[str]],
    fix: Mapping[str, Any],
    data: Dataset,
    locale: Locale,
    entities: Mapping[str, EntityDef],
    proposed: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """The spec a person writes: each labelled column's first field among the records mapped, written as the rules
    write that field's type, the references between those records, then the shape's fix."""
    target: str = fix.get("target", label["target"][0])
    children: list[str] = list(fix.get("children", label.get("children") or []))
    created = [target, *children]
    chosen: dict[str, str] = {}
    for column, choices in fields_label.items():
        first = next((c for c in choices if c.split(".", 1)[0] in created), None)
        if first is not None and first not in chosen:
            chosen[first] = column
    currency_column = next((c for f, c in chosen.items() if f.endswith(".currency")), None)
    currency: Expr | None = Literal(locale.currency) if locale.currency else None
    if currency_column is not None:
        currency = call("upper", call("trim", col(currency_column)))
    fields: dict[str, dict[str, str]] = {e: {} for e in created}
    for choice, column in chosen.items():
        entity, name = choice.split(".", 1)
        spec = {f.name: f.spec for f in entities[entity].fields}.get(name) or MAPPABLE_COMMON.get(name)
        expr = None if spec is None else value(spec, data.column(column), locale, currency)
        if expr is not None:
            fields[entity][name] = unparse(expr)
    for child in children:
        for f in entities[child].fields:
            if f.type is FieldType.REF and f.spec.ref == target:
                fields[child].setdefault(f.name, unparse(ref(target)))
        for f in entities[target].fields:
            if f.type is FieldType.REF and f.spec.ref == child:
                fields[target].setdefault(f.name, unparse(ref(child)))
    for name, expr in (fix.get("fields") or {}).items():
        entity, field_name = name.split(".", 1)
        if expr is None:
            fields[entity].pop(field_name, None)
        else:
            fields[entity][field_name] = expr
    proposed = proposed or {}
    filters = fix.get("row_filters", [f["exclude"] for f in proposed.get("row_filters", [])])
    doc: dict[str, Any] = {
        "mapping_spec_version": proposed.get("mapping_spec_version", "1.0"),
        "dataset_id": data.dataset_id,
        "target_entity": target,
        "version": int(proposed.get("version", 0)) + 1,
        "status": "ACCEPTED",
        "confidence": 1.0,
        "source_pk": fix.get("source_pk") or proposed.get("source_pk") or source_key(data, [])[0],
        "fields": {name: {"expr": expr, "confidence": 1.0} for name, expr in fields[target].items()},
        "provenance": {"proposer": "rules:scripted-review", **REVIEWER},
    }
    if children:
        doc["also_creates"] = children
        doc["child_mappings"] = {
            c: {"fields": {name: {"expr": expr, "confidence": 1.0} for name, expr in fields[c].items()}}
            for c in children
        }
    if filters:
        doc["row_filters"] = [{"exclude": f} for f in filters]
    if "unpivot" in proposed:
        doc["unpivot"] = proposed["unpivot"]
    return doc


def accepted(doc: Mapping[str, Any]) -> dict[str, Any]:
    """The version as it loads: a draft is one a person accepts as it is."""
    if doc["status"] == "DRAFT":
        return {**doc, "status": "ACCEPTED", "provenance": {**doc["provenance"], **REVIEWER}}
    return dict(doc)


def loads(
    doc: Mapping[str, Any],
    data: Dataset,
    bronze: Bronze,
    work: Path,
    entities: Mapping[str, EntityDef],
    expected: Mapping[str, Mapping[str, int]] | None = None,
) -> str | None:
    """None when the accepted ``doc`` compiles and its dry run passes (or quarantines exactly ``expected``), else
    why not, without values."""
    doc = accepted(doc)
    try:
        compiled = compile_spec(
            doc,
            columns=bronze.columns,
            entities=entities,
            dictionary=field_dictionary(),
            tenant_id=TENANT,
            source_id=data.source_id,
            stream=data.stream,
        )
    except TransformError as exc:
        return f"compile: {'; '.join(exc.problems)}"
    folder = work / uuid.uuid4().hex
    folder.mkdir()
    rows = folder / "sample.parquet"
    rows.write_bytes(bronze.sample.read_bytes())  # the dry run reads inside its own folder
    result = dry_run(compiled, rows, folder, keys=KEYS)
    if result.passed:
        return None
    quarantined = {e.entity: dict(e.reasons) for e in result.entities if e.reasons}
    if expected is not None and quarantined == expected:
        return None
    return "dry run: " + "; ".join(
        f"{a.name}: {', '.join(a.reasons)}" for a in result.assertions if not a.passed
    )


def accept(
    entities: Mapping[str, EntityDef],
    index: EntityIndex,
    answers: Mapping[str, Any],
    bronze: dict[str, Bronze],
    work: Path,
    tools: Callable[[str], bool],
    prefix: str = "",
) -> Outcome:
    """Each corpus table under ``prefix`` with a CBM entity: accepted (``docs`` keeps the version), waiting or
    failed."""
    labels, every = bench.labels(), bench.datasets()
    representative = {bench.shape(k, d): k for k, d in sorted(every.items(), reverse=True)}
    out = Outcome()
    dictionary = field_dictionary()
    for key, table in sorted(every.items()):
        label = labels[key]
        if not label["target"] or not key.startswith(prefix):
            continue
        shape_key = representative[bench.shape(key, table)]
        data = replace(table, dataset_id=str(uuid.uuid5(uuid.NAMESPACE_URL, key)))
        if key not in bronze:
            if tools(key):
                out.failed.append(f"{key}: no Bronze")
            else:  # its review entry, if any, is checked where the parser runs
                out.not_here.append(key)
                out.used |= {shape_key} & REVIEW.keys()
            continue
        locale, _ = bench.locale(key)
        args = {
            "version": 1,
            "threshold": TAU_AUTO,
            "tenant_id": TENANT,
            "entities": entities,
            "dictionary": dictionary,
        }
        answer = answers.get(shape_key, {}).get("value")
        decision, read = step(entities, index, answer, data, locale, args)
        fix = REVIEW.get(shape_key)
        if decision is None:
            why: str | None = "no version"
        elif decision.document["target_entity"] not in label["target"]:
            why = f"target {decision.document['target_entity']}"
        else:
            why = loads(decision.document, data, bronze[key], work, entities)
        if decision is not None and why is None:
            if fix is not None and fix.get("waits"):
                out.failed.append(f"{key}: loads as proposed, but review.json says it waits")
            else:
                (out.auto if decision.status == "AUTO_ACCEPTED" else out.proposed).append(key)
                out.docs[key] = accepted(decision.document)
            continue
        if fix is None:
            out.failed.append(f"{key}: {why}, and review.json has no entry for {shape_key}")
            continue
        out.used.add(shape_key)
        if fix.get("waits"):
            out.waits.append(key)
            continue
        doc = reviewed(
            label,
            labels[shape_key].get("fields") or {},
            fix,
            read,
            locale,
            entities,
            decision.document if decision is not None else None,
        )
        why = loads(doc, data, bronze[key], work, entities, fix.get("quarantined"))
        if why is None:
            out.reviewed.append(key)
            out.docs[key] = doc
        else:
            out.failed.append(f"{key} (reviewed): {why}")
    return out


def tools_here(key: str) -> bool:
    """Whether the programs a table's parser needs are installed (CI and the build server have mdbtools)."""
    if ".mdb" in key:
        from parse_worker.formats.access import tools_available

        return bool(tools_available())
    return True


def test_every_corpus_dataset_is_accepted_and_loads(
    entities: dict[str, EntityDef],
    index: EntityIndex,
    answers: dict[str, Any],
    bronze: dict[str, Bronze],
    tmp_path: Path,
) -> None:
    out = accept(entities, index, answers, bronze, tmp_path, tools_here)
    assert not out.failed, "\n".join(out.failed)
    total = len(out.auto) + len(out.proposed) + len(out.reviewed) + len(out.waits) + len(out.not_here)
    assert total == DATASETS
    assert len(out.auto) + len(out.proposed) >= ACCEPTED_WITHOUT_EDIT
    assert out.used == set(REVIEW), f"review.json entries no table needs: {sorted(set(REVIEW) - out.used)}"
    print(
        f"\naccepted without review {len(out.auto)}, as proposed {len(out.proposed)}, after review "
        f"{len(out.reviewed)}, waiting {len(out.waits)}, not parsed here {len(out.not_here)}"
    )


def test_every_review_says_why() -> None:
    for key, fix in REVIEW.items():
        assert fix.get("why"), key
        assert set(fix) <= {
            "why",
            "waits",
            "target",
            "children",
            "fields",
            "source_pk",
            "row_filters",
            "quarantined",
        }
        assert key in bench.labels(), key

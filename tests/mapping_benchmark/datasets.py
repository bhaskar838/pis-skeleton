"""Every corpus table as the mapping worker sees it (P2-T4a).

Each file goes through the corpus harness (Phase 1's parsers, in-process, ``tests/corpus/harness.py``). Each Bronze
table it writes is profiled by the profiler the ingest runs (``control_api.profiling``) and kept as
``raw_registry.column_profile`` holds it, less the values. What is kept: names, types, formats, semantic types, PII
classes and counts. ``mapping_worker.store.profiled_column`` reads each column, as it reads a stored profile.

The result is a snapshot per file, ``fixtures/corpus/expected/<file>.mapping.json`` beside its ``.bronze.json``, with
tables keyed ``<file>[/<member>] :: <table>`` as in ``fixtures/corpus/labels.json``. The classification benchmark
reads the snapshots, so it runs without parsing. ``test_datasets.py`` holds them to the code: ``DCS_UPDATE_GOLDEN=1``
rewrites them.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType
from typing import Any

from control_api import profiling
from control_api.registry import MAX_NAME
from mapping_worker.facts import Dataset, Locale
from mapping_worker.store import profiled_column

ROOT = Path(__file__).resolve().parents[2]
CORPUS = ROOT / "fixtures" / "corpus"
EXPECTED = CORPUS / "expected"
LABELS = CORPUS / "labels.json"
MODEL_RUNS = CORPUS / "model"  # one real-model run's answers per model and prompt (run_model.py)
WITH_TABLES = ("tables", "archive")  # manifest outcomes whose files yield tables
# SPEC §14.5: Brightpath is a UK agency; the others run as Indian businesses, as the corpus's fixtures do
LOCALES = {"d_brightpath_agency": (Locale("GB", "GBP"), "eu-west-2")}
INDIA = (Locale("IN", "INR"), "ap-south-1")


def harness() -> ModuleType:
    name = "corpus_harness"  # the name tests/corpus/test_corpus.py loads it under
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, ROOT / "tests" / "corpus" / "harness.py")
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module  # dataclasses look their module up while the class is built
        spec.loader.exec_module(module)
    return sys.modules[name]


def manifest_files() -> list[dict[str, Any]]:
    files: list[dict[str, Any]] = json.loads((CORPUS / "manifest.json").read_text(encoding="utf-8"))["files"]
    return files


def table_keys(seen: dict[str, Any], path: str) -> Iterator[tuple[str, dict[str, Any]]]:
    """A pipeline result's tables, keyed, in the order the harness parses them: the file's own (an e-mail's
    included), then each archive member's."""
    for t in seen.get("tables") or []:
        yield f"{path} :: {t['name']}", t
    for t in (seen.get("root") or {}).get("tables") or []:
        yield f"{path} :: {t['name']}", t
    for member in seen.get("members") or []:
        for t in member.get("tables") or []:
            yield f"{path}/{member['path']} :: {t['name']}", t


def _kept(stats: dict[str, Any], values: bool = False) -> dict[str, Any]:
    """The statistics the mapping steps read, without values (no top values, minimum or maximum) unless ``values``:
    then with the top values the prompt's samples come from (``run_model.py``, never in a snapshot)."""
    kept: dict[str, Any] = {}
    if values and isinstance(stats.get("top_values"), list):
        kept["top_values"] = stats["top_values"]
    if isinstance(stats.get("format"), str):
        kept["format"] = stats["format"]
    if stats.get("ambiguous") is True:
        kept["ambiguous"] = True
    if isinstance((stats.get("semantic") or {}).get("type"), str):
        kept["semantic"] = {"type": stats["semantic"]["type"]}
    if isinstance((stats.get("pii") or {}).get("class"), str):
        kept["pii"] = {"class": stats["pii"]["class"]}
    return kept


def profile(datasets: list[Any], out: Path, values: bool = False) -> list[dict[str, Any]]:
    """Profile Bronze tables as the ingest does, in a DuckDB sandboxed to the parse's work directory."""
    found = []
    for ds in datasets:
        files = [(out / ds.dataset / part.file).resolve().as_posix() for part in ds.parts]
        originals = dict(zip(ds.columns, ds.original_columns, strict=True))
        con = profiling.connect_sandboxed(out.parent, threads=1, memory_mb=512)
        try:
            scanned, profiles = profiling.profile_columns(con, files, list(ds.columns), originals)
        finally:
            con.close()
        columns = [
            {
                "name": p.name,
                "original_name": p.original_name,
                "inferred_type": p.inferred_type,
                "null_count": p.null_count,
                "distinct_count": p.distinct_count,
                "stats": _kept(p.stats, values),
            }
            for p in profiles
        ]
        found.append(
            {
                "name": ds.name[:MAX_NAME],
                "stream": ds.dataset,
                "row_count": ds.row_count,
                "scanned_rows": scanned,
                "columns": columns,
            }
        )
    return found


def with_tables() -> list[dict[str, Any]]:
    """The manifest's files that yield tables."""
    return [e for e in manifest_files() if e["expect"]["outcome"] in WITH_TABLES]


def snapshot_path(entry: dict[str, Any]) -> Path:
    return EXPECTED / f"{entry['path']}.mapping.json"


def build(entry: dict[str, Any], values: bool = False) -> dict[str, dict[str, Any]]:
    """Parse and profile one corpus file: what its snapshot holds (with the top values, for ``values``)."""
    h = harness()
    profiled: list[dict[str, Any]] = []

    def hook(datasets: list[Any], out: Path) -> None:
        profiled.extend(profile(datasets, out, values))

    h.ON_BRONZE.append(hook)
    try:
        seen = h.observe(CORPUS / entry["path"])
    finally:
        h.ON_BRONZE.remove(hook)
    keyed = list(table_keys(seen, entry["path"]))
    assert len(keyed) == len(profiled), entry["path"]
    tables: dict[str, dict[str, Any]] = {}
    for (key, snap), found in zip(keyed, profiled, strict=True):
        # the hook saw the parses in the order the result lists their tables
        assert (found["name"], [c["name"] for c in found["columns"]]) == (
            snap["name"][:MAX_NAME],
            snap["columns"],
        )
        assert key not in tables, key
        tables[key] = found
    return tables


def dumps(tables: dict[str, dict[str, Any]]) -> str:
    return json.dumps({"tables": tables}, ensure_ascii=False, indent=1) + "\n"


def file_of(key: str) -> str:
    """The file a table came from, as ``mapping_worker.store.file_name`` reads it from the registry: the archive
    member's last part, else the uploaded file. Keys are ``<tenant>/<file>[/<member>] :: <table>``."""
    return key.split(" :: ", 1)[0].rsplit("/", 1)[-1]


def route_parser(entry: dict[str, Any]) -> str | None:
    """The parser the harness routed a file to (its Bronze snapshot): the registry's parser family. An archive's
    members get the archive's, which no template is bound to."""
    path = EXPECTED / f"{entry['path']}.bronze.json"
    if not path.exists():
        return None
    parser = json.loads(path.read_text(encoding="utf-8")).get("route", {}).get("parser")
    return parser if isinstance(parser, str) else None


def to_dataset(key: str, table: dict[str, Any], parser: str | None = None) -> Dataset:
    return Dataset(
        dataset_id=key,
        name=table["name"],
        source_id=key.split("/", 1)[0],  # the corpus tenant
        stream=table["stream"],
        row_count=table["row_count"],
        scanned_rows=table["scanned_rows"],
        columns=tuple(profiled_column(c) for c in table["columns"]),
        file=file_of(key),
        parser=parser,
    )


def datasets() -> dict[str, Dataset]:
    """Every snapshot's tables, as ``mapping_worker.store.dataset`` would return them."""
    found: dict[str, Dataset] = {}
    for entry in with_tables():
        path = snapshot_path(entry)
        if path.exists():
            tables = json.loads(path.read_text(encoding="utf-8"))["tables"]
            parser = route_parser(entry)
            found.update((key, to_dataset(key, t, parser)) for key, t in tables.items())
    return found


def labels() -> dict[str, dict[str, Any]]:
    tables: dict[str, dict[str, Any]] = json.loads(LABELS.read_text(encoding="utf-8"))["tables"]
    return tables


def shape(key: str, data: Dataset) -> tuple[str, tuple[str, ...]]:
    """The corpus tenant and the headers: one export's monthly files are one shape."""
    return key.split("/", 1)[0], tuple(c.name for c in data.columns)


def shapes(tables: dict[str, Dataset]) -> dict[str, Dataset]:
    """The first table of each shape, by key: twelve monthly exports count, and are asked about, once."""
    first: dict[tuple[str, tuple[str, ...]], str] = {}
    for key in sorted(tables):
        first.setdefault(shape(key, tables[key]), key)
    return {key: tables[key] for key in first.values()}


def locale(key: str) -> tuple[Locale, str]:
    """The organisation a corpus tenant runs as, and its Bedrock region."""
    return LOCALES.get(key.split("/", 1)[0], INDIA)


def model_run(model: str, prompt: str) -> dict[str, Any]:
    """A recorded run's answers by shape (``run_model.py``)."""
    path = MODEL_RUNS / f"{model}@{prompt}.json"
    run: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return run

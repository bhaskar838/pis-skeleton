"""One corpus file through Phase 1, in-process: what the ingest worker and the parse sandbox would make of it.

* A file is sniffed and routed (``pipeline.route_decision``). A file for the main sandbox is parsed to Bronze
  (``parse_to_bronze``) and every table is summarised: name, locator, columns, header cells as found, row count,
  warnings, the first rows and a hash of all of them. A ``ParseError`` is a quarantine with its reason; any other
  exception is ``PARSE_FAILED``, as in ``parse_sandbox.job``.
* A PDF goes to the ``parse-docs`` queue and is read the way its sandbox would (``parse_docs.testing``, the PDF
  reader that runs without Docling). Other documents and images are only routed: Docling lives in the parse-docs
  image, and a picture's text depends on Tesseract and the fonts of the machine that drew it.
* An archive or e-mail file is expanded level by level under the panel's default budget, its members sniffed and
  routed, companions paired (a FoxPro table and its memo) and each routed member parsed: the same steps as
  ``ArchiveActivities`` without the malware scanner, the database and S3 (``services/parse_worker/tests`` covers
  the activity itself).

``observe(path)`` returns plain JSON data, so a snapshot is ``json.dumps(observe(path))``.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pyarrow.parquet as pq

from control_api.config.catalog import SETTINGS_BY_KEY
from parse_worker.archives import (
    DEPTH,
    EXPANDED,
    GIB,
    INDEX_EXTENSIONS,
    LEVEL,
    MEMO_EXTENSIONS,
    PARSED,
    PENDING,
    QUARANTINED,
    RATIO_FREE_BYTES,
    WAITING,
    Budget,
    _Member,
    nothing_found,
    pair_companions,
    unwrapped_name,
)
from parse_worker.contracts import (
    ARCHIVE,
    ARCHIVE_LIMIT_EXCEEDED,
    CORRUPT_FILE,
    NO_TABLES_FOUND,
    UNSUPPORTED_FORMAT,
    SniffResult,
)
from parse_worker.formats.archive import Limits, expand
from parse_worker.formats.base import ROW_NUMBER, SOURCE_LOCATOR, ParseError, ParseSource, rust_panic
from parse_worker.formats.bronze import BronzeDataset, parse_to_bronze
from parse_worker.formats.copybook import COPYBOOK, DATA_FORMATS
from parse_worker.formats.email import MAIL_PARSER, MESSAGE_FORMATS
from parse_worker.formats.registry import Registry, default_registry
from parse_worker.handover import HANDED
from parse_worker.pipeline import route_decision
from parse_worker.sandbox_protocol import PARSE_FAILED
from parse_worker.sniff import FileSource, extension_of, sniff

HEAD_ROWS = 5
COPYBOOK_MEMO = "cpy"
REGISTRY: Registry = default_registry()
# Called with each parse's Bronze tables while their files exist (the mapping benchmark profiles them there).
ON_BRONZE: list[Callable[[list[BronzeDataset], Path], None]] = []


# -------------------------------------------------------------------------------------------------- tables
def table_snapshots(datasets: list[BronzeDataset], out: Path) -> list[dict[str, Any]]:
    """What a reviewer needs to see in a diff: the table's shape, its first rows and a hash of every row."""
    snaps = []
    for ds in datasets:
        digest = hashlib.sha256()
        head: list[list[str | None]] = []
        for part in ds.parts:
            table = pq.read_table(out / ds.dataset / part.file)
            values = [table.column(c).to_pylist() for c in ds.columns]
            locators = table.column(SOURCE_LOCATOR).to_pylist()
            numbers = table.column(ROW_NUMBER).to_pylist()
            for i, locator in enumerate(locators):
                row = [column[i] for column in values]
                if len(head) < HEAD_ROWS:
                    head.append(row)
                line = json.dumps([numbers[i], row, locator], ensure_ascii=False, separators=(",", ":"))
                digest.update(line.encode() + b"\n")
        snaps.append(
            {
                "name": ds.name,
                "locator": ds.locator,
                "columns": ds.columns,
                "original_columns": ds.original_columns,
                "row_count": ds.row_count,
                "warnings": ds.warnings,
                "schema_hash": ds.schema_hash,
                "head": head,
                "rows_sha256": digest.hexdigest(),
            }
        )
    return snaps


def parse(
    parser: str, sniffed: SniffResult, path: Path, memo: tuple[Path, str] | None = None
) -> dict[str, Any]:
    """Parse one file as a sandbox job does: a copy named ``input``, the memo as ``memo.<kind>``, Bronze in ``out``."""
    with tempfile.TemporaryDirectory(prefix="dcs-corpus-") as tmp:
        work = Path(tmp)
        local = work / "input"
        shutil.copyfile(path, local)
        memo_path = None
        if memo is not None:
            memo_path = work / f"memo.{memo[1]}"
            shutil.copyfile(memo[0], memo_path)
        out = work / "out"
        out.mkdir()
        try:
            datasets = parse_to_bronze(REGISTRY.get(parser), ParseSource(local, sniffed, memo_path), out)
        except ParseError as exc:
            return {"outcome": "quarantined", "reason": exc.reason, "detail": exc.detail[:500]}
        except Exception as exc:
            return {"outcome": "quarantined", "reason": PARSE_FAILED, "detail": type(exc).__name__}
        except BaseException as exc:  # parse_sandbox.job: a Rust panic is a parser bug too
            if not rust_panic(exc):
                raise
            return {"outcome": "quarantined", "reason": PARSE_FAILED, "detail": type(exc).__name__}
        if not datasets:
            return {"outcome": "quarantined", "reason": NO_TABLES_FOUND, "detail": ""}
        for hook in ON_BRONZE:
            hook(datasets, out)
        return {"outcome": "tables", "tables": table_snapshots(datasets, out)}


# ------------------------------------------------------------------------------------------------ archives
def default_budget(root_size: int) -> Budget:
    """``ArchiveActivities._budget`` with the panel's default limits (Wheels)."""

    def default(key: str) -> int:
        return int(SETTINGS_BY_KEY[f"wheels.archive_max_{key}"].default)

    depth, entries, ratio, gigabytes = (
        default("depth"),
        default("entries"),
        default("ratio"),
        default("expanded_gb"),
    )
    size_cap = gigabytes * GIB
    ratio_cap = max(ratio * root_size, RATIO_FREE_BYTES)
    return Budget(depth, entries, min(size_cap, ratio_cap), ratio, gigabytes, ratio_cap < size_cap)


class _Stop(Exception):  # noqa: N818 - mirrors archives._QuarantineError
    def __init__(self, reason: str, detail: str) -> None:
        super().__init__(reason)
        self.reason, self.detail = reason, detail


@dataclass
class _Tree:
    budget: Budget
    work: Path
    members: list[_Member] = field(default_factory=list)
    entries: int = 0
    bytes: int = 0
    links: int = 0
    damaged: int = 0
    depth: int = 0
    levels: int = 0


def _expand(tree: _Tree, sniffed: SniffResult, path: Path, parent: _Member | None, filename: str) -> None:
    depth = (parent.depth if parent else 0) + 1
    if depth > tree.budget.depth:
        raise _Stop(ARCHIVE_LIMIT_EXCEEDED, tree.budget.message(DEPTH))
    tree.levels += 1
    level = tree.work / f"level-{tree.levels:05d}"
    level.mkdir()
    limits = Limits(tree.budget.entries - tree.entries, tree.budget.bytes - tree.bytes)
    try:
        expansion = expand(path, sniffed.format, level, limits)
    except ParseError as exc:
        if exc.reason == ARCHIVE_LIMIT_EXCEEDED:
            raise _Stop(ARCHIVE_LIMIT_EXCEEDED, tree.budget.message(exc.detail)) from None
        reason, detail = exc.reason, exc.detail
    except Exception as exc:
        reason, detail = PARSE_FAILED, type(exc).__name__
    else:
        tree.entries += expansion.entries
        tree.bytes += expansion.bytes
        tree.links += expansion.links
        tree.damaged += int(expansion.damaged)
        tree.depth = max(tree.depth, depth)
        container = parent.path if parent else filename
        for item in expansion.members:
            name = item.name or unwrapped_name(container)
            member = _Member(
                n=len(tree.members) + 1,
                path=f"{parent.path}{LEVEL}{name}" if parent else name,
                parent=parent.n if parent else None,
                depth=depth,
                size=item.size,
            )
            tree.members.append(member)
            if item.file is None:
                member.reason = item.refused
                continue
            _inspect(tree, member, level / item.file, name)
        return
    if parent is None:
        raise _Stop(reason or CORRUPT_FILE, detail)
    parent.outcome, parent.reason = QUARANTINED, reason


def _inspect(tree: _Tree, member: _Member, local: Path, name: str) -> None:
    sniffed = sniff(FileSource(local), extension_of(name))
    member.format = sniffed.format
    route = route_decision(sniffed, REGISTRY)
    if route.parser == ARCHIVE:
        member.outcome = EXPANDED
        _expand(tree, sniffed, local, member, "")
        if member.outcome == EXPANDED and sniffed.format in MESSAGE_FORMATS:
            member.parser, member.sniff, member.local = MAIL_PARSER, sniffed, local
    elif route.parser is not None and route.queue is not None:
        member.outcome, member.parser, member.queue = HANDED, route.parser, route.queue
    elif route.parser is not None:
        member.outcome, member.parser, member.sniff, member.local = PENDING, route.parser, sniffed, local
    elif route.reason == UNSUPPORTED_FORMAT and (
        sniffed.format == COPYBOOK or member.folder_and_name[2] in MEMO_EXTENSIONS | INDEX_EXTENSIONS
    ):
        member.outcome, member.reason, member.local = WAITING, route.reason, local
    elif route.reason == UNSUPPORTED_FORMAT and sniffed.format in DATA_FORMATS:
        member.reason, member.sniff, member.local = route.reason, sniffed, local
    else:
        member.reason = route.reason


def observe_archive(path: Path, sniffed: SniffResult) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="dcs-corpus-archive-") as tmp:
        tree = _Tree(default_budget(path.stat().st_size), Path(tmp))
        try:
            _expand(tree, sniffed, path, None, path.name)
        except _Stop as stop:
            return {"outcome": "quarantined", "reason": stop.reason, "detail": stop.detail}
        pair_companions(tree.members)
        found: dict[str, Any] = {}
        tables = 0
        if sniffed.format in MESSAGE_FORMATS:  # an e-mail file's own messages table comes first (ADR-0032)
            found["root"] = parse(MAIL_PARSER, sniffed, path)
            tables += len(found["root"].get("tables", []))
        members = []
        for m in tree.members:
            snap: dict[str, Any] = {"path": m.path, "depth": m.depth, "size": m.size, "format": m.format}
            if m.parser is not None and m.sniff is not None and m.local is not None:
                memo = None
                if m.memo is not None and m.memo.local is not None:
                    kind = COPYBOOK_MEMO if m.memo.format == COPYBOOK else m.memo.folder_and_name[2]
                    memo = (m.memo.local, kind)
                result = parse(m.parser, m.sniff, m.local, memo)
                if result["outcome"] == "tables":
                    m.outcome, m.datasets = PARSED, len(result["tables"])
                    tables += m.datasets
                elif m.outcome != EXPANDED:  # an attached e-mail stays an archive whatever its own table gave
                    m.outcome, m.reason = QUARANTINED, result["reason"]
                snap.update(
                    outcome=m.outcome, parser=m.parser, **{k: v for k, v in result.items() if k != "outcome"}
                )
            else:
                snap.update(outcome=m.outcome, reason=m.reason, parser=m.parser)
                if m.queue is not None:
                    snap["queue"] = m.queue
                if m.companion_of is not None:
                    snap["companion_of"] = m.companion_of
            members.append(snap)
        found["archive"] = {"entries": tree.entries, "expanded_bytes": tree.bytes, "depth": tree.depth}
        found["archive"].update(links=tree.links, damaged=tree.damaged)
        found["members"] = members
        handed = sum(1 for m in tree.members if m.outcome == HANDED)
        if not tables and not handed:
            reason, detail = nothing_found([m.report() for m in tree.members])
            return {"outcome": "quarantined", "reason": reason, "detail": detail, **found}
        return {"outcome": "archive", **found}


# --------------------------------------------------------------------------------------------------- files
def observe(path: Path) -> dict[str, Any]:
    """The pipeline's result for one received file, as JSON data."""
    sniffed = sniff(FileSource(path), extension_of(path.name))
    route = route_decision(sniffed, REGISTRY)
    seen: dict[str, Any] = {
        "sniff": {"format": sniffed.format, "encoding": sniffed.encoding, "flags": sorted(sniffed.flags)},
        "route": {"parser": route.parser, "queue": route.queue, "reason": route.reason},
    }
    if route.parser is None:
        return {**seen, "outcome": "quarantined", "reason": route.reason}
    if route.parser == ARCHIVE:
        return {**seen, **observe_archive(path, sniffed)}
    if route.queue is not None:
        handed: dict[str, Any] = {**seen, "outcome": "handed"}
        if route.parser == "documents" and sniffed.format == "pdf":
            from parse_docs.testing import snapshot_file

            handed["parse_docs"] = snapshot_file(path)
        return handed
    return {**seen, **parse(route.parser, sniffed, path)}

"""``ingest.archive``: an archive and everything in it, into the upload's one Bronze batch (P1-T8a, ADR-0024).

1. **Expand, level by level.** The sandbox unpacks one archive at a time (``formats.archive``, op ``expand``) under
   what is left of the upload's budget: the panel limits on nesting depth, entries, expanded bytes and the expansion
   ratio. The budget covers the whole tree, so nesting cannot multiply it.
2. **Every member is treated like a received file.** It is hashed, scanned by clamd and sniffed, then routed by the
   same rules as an upload (``pipeline.route_decision``). An inner archive is expanded in turn, depth-first. Malware
   in any member, or a crossed limit, stops the upload before anything reaches Bronze.
3. **Parse.** Once the whole tree is expanded and clean, each routed member goes through the sandbox as a file of its
   own. Its datasets join the upload's batch, numbered on from the previous member's, and the parse report names the
   member each came from (``archive_member``, which the manifest puts in the source locator) and lists every member
   with its outcome. A member the router or its parser rejects is quarantined on its own; the upload is ingested if
   any member gave a dataset. A dBase table's memo file (``SALES.FPT``/``SALES.DBT`` beside ``SALES.DBF``, P1-T6a)
   travels to the sandbox with the table; it and the table's index files (``.cdx``, ``.mdx``, …) are its
   ``companion`` members, not unsupported files. A COBOL copybook (``CUSTOMERS.CPY``, P1-T7d, ADR-0033) is the
   companion of every data file of its name in its folder (``CUSTOMERS.DAT``): each is read with it by the
   ``copybook`` parser, instead of as delimited text or not at all.
4. **Hand over.** A member routed to another queue's workers (documents and images: ``parse-docs``; SQL dumps:
   ``restore``) never reaches the main sandbox: it is ``handed`` over (ADR-0031, ADR-0034). Once the rest is parsed,
   it is written to the tenant's transient ``handover/`` area with the archive's state (``handover``), and the
   activity returns the counts so far with ``handed``, the state's key and the ``queues`` the members wait on;
   ``ingest.archive_documents`` runs on each of those queues' workers in turn (``archive_docs``), and the last
   finishes the batch and writes the report. An archive with nothing to hand over is finished here.
5. **E-mail files** (ADR-0032) are containers too: their attachments are the members. An ``.eml``, ``.msg`` or
   ``.mbox`` also has a messages table of its own (parser ``email``): the received file's comes first in the batch
   (no ``archive_member``; the report's ``root`` section says what it gave), a member's is parsed with the other
   members while the member stays ``archive``.

Member names never travel through Temporal's history (the workflow gets counts): they stay on the worker's disk
during the activity and in the parse report afterwards. ``TMPDIR`` must hold the expanded tree
(``wheels.archive_max_expanded_gb``) plus one member's Bronze output.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
import shutil
import tempfile
import uuid
from collections import Counter
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sqlalchemy import select
from temporalio import activity
from temporalio.exceptions import ApplicationError

from control_api.config import ConfigRegistry
from control_api.db import Database
from control_api.models import Upload
from control_api.realtime import Publisher
from control_api.settings import ControlSettings
from dcs_common import context
from dcs_contracts.workflows import IngestFileInput
from parse_worker.bronze_store import (
    BronzeOutputError,
    StoredDataset,
    parse_report,
    put_once,
    report_key,
    upload_bronze,
)
from parse_worker.contracts import (
    ARCHIVE,
    ARCHIVE_LIMIT_EXCEEDED,
    CORRUPT_FILE,
    DATABASE_TOO_LARGE,
    MALWARE_DETECTED,
    NO_TABLES_FOUND,
    PARSE_DOCS_TASK_QUEUE,
    PARSER_DISABLED,
    UNSUPPORTED_FORMAT,
    ArchiveOutcome,
    ParseInput,
    SniffResult,
)
from parse_worker.events import publish_status
from parse_worker.formats.archive import ARCHIVE_VERSION, ENTRIES, LISTING, Limits
from parse_worker.formats.bronze import NUMBERED_RE, BronzeDataset
from parse_worker.formats.copybook import COPYBOOK, DATA_FORMATS
from parse_worker.formats.email import MAIL_PARSER, MESSAGE_FORMATS
from parse_worker.formats.registry import Registry, default_registry
from parse_worker.handover import (
    HANDED,
    Handed,
    member_key,
    put_member,
    state_bytes,
    state_key,
    transient_args,
)
from parse_worker.inspection import READ_SIZE, file_chunks, keepalive, scan_segments, scanner_failure
from parse_worker.parsing import ensure_isolated, s3_chunks
from parse_worker.pipeline import parsers_off, route_decision
from parse_worker.sandbox_client import Memo, SandboxClient, SandboxError, unix_socket
from parse_worker.scan import MIB, Clamd, ScannerError
from parse_worker.sniff import FileSource, extension_of, sniff
from parse_worker.storage import upload_put_args

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from mypy_boto3_s3 import S3Client

GIB = 1024 * MIB
RATIO_FREE_BYTES = 64 * MIB  # the ratio limit applies above this: smaller expansions cannot exhaust anything
LEVEL = "!/"  # an inner archive's boundary in a member path: "inner.zip!/data/sales.csv"
DEPTH = "depth"
# A bare compressed file's member is named after it: sales.csv.gz -> sales.csv, data.tgz -> data.tar.
_UNWRAP = {
    ".gz": "",
    ".gzip": "",
    ".bz2": "",
    ".xz": "",
    ".zst": "",
    ".zstd": "",
    ".tgz": ".tar",
    ".tbz": ".tar",
    ".tbz2": ".tar",
    ".txz": ".tar",
    ".tzst": ".tar",
}
_INDEX = re.compile(r"^t\d+")

# Member outcomes in the parse report. A companion is read with (or ignored for) the file beside it: a dBase table's
# memo or index file, a data file's copybook; WAITING is a candidate companion until the whole tree is expanded and
# pairing is done; HANDED (``handover``) waits for another queue's workers, which leave it parsed or quarantined.
PARSED, QUARANTINED, EXPANDED, PENDING = "parsed", "quarantined", "archive", "pending"
COMPANION, WAITING = "companion", "waiting"
DBF = "dbf"
MEMO_EXTENSIONS = frozenset({"fpt", "dbt"})  # memo files: their values belong to the table
INDEX_EXTENSIONS = frozenset({"cdx", "idx", "mdx", "ndx", "ntx"})  # index files: nothing to read
COPYBOOK_MEMO = "cpy"  # the memo kind a copybook travels to the sandbox as (``MEMO_KINDS``)


def unwrapped_name(name: str) -> str:
    base = name.rsplit(LEVEL, 1)[-1].rsplit("/", 1)[-1]
    stem, dot, ext = base.rpartition(".")
    suffix = f".{ext.lower()}"
    if dot and stem and suffix in _UNWRAP:
        return stem + _UNWRAP[suffix]
    return base or "data"


@dataclass(frozen=True)
class Budget:
    """The upload's limits (panel, Wheels) for its whole archive tree."""

    depth: int
    entries: int
    bytes: int
    ratio: int
    gigabytes: int
    by_ratio: bool  # the ratio, not the size cap, sets ``bytes``

    def message(self, which: str) -> str:
        """The data-free explanation kept with the run (``which``: depth, entries or bytes)."""
        if which == DEPTH:
            return f"archives are nested more than {self.depth} levels deep"
        if which == ENTRIES:
            return f"the archive holds more than {self.entries:,} entries"
        if which == LISTING:
            return "the archive's file names are too long to list"
        if self.by_ratio:
            return f"the archive expands to more than {self.ratio} times its size"
        return f"the archive expands to more than {self.gigabytes} GB"


@dataclass
class _Member:
    n: int
    path: str
    parent: int | None
    depth: int
    size: int
    sha256: str | None = None
    format: str | None = None
    outcome: str = QUARANTINED
    reason: str | None = None
    parser: str | None = None
    datasets: int = 0
    local: Path | None = None
    sniff: SniffResult | None = None
    companion_of: int | None = (
        None  # the member this memo, index or copybook file belongs to (the first, for a copybook)
    )
    memo: _Member | None = (
        None  # the member read with this one: a dBase table's memo file, a data file's copybook
    )
    queue: str | None = None  # the queue whose workers parse a handed member

    def report(self) -> dict[str, Any]:
        return {
            "n": self.n,
            "path": self.path,
            "parent": self.parent,
            "depth": self.depth,
            "size": self.size,
            "sha256": self.sha256,
            "format": self.format,
            "outcome": self.outcome,
            "reason": self.reason,
            "parser": self.parser,
            "datasets": self.datasets,
            "companion_of": self.companion_of,
        }

    @property
    def folder_and_name(self) -> tuple[str, str, str]:
        """(folder within its archive, case-folded stem, case-folded extension): what pairs a table and its memo."""
        folder, _, name = self.path.rpartition("/")
        stem, dot, ext = name.rpartition(".")
        return folder, (stem if dot else name).casefold(), (ext if dot else "").casefold()


def _data_file(m: _Member) -> bool:
    """A member a copybook could describe: text routed to the delimited parser, or a file no parser reads, kept on
    disk until pairing (``binary``, ``ebcdic-text``, ``log``)."""
    if m.local is None or m.format not in DATA_FORMATS:
        return False
    return m.outcome == PENDING or (m.outcome == QUARANTINED and m.reason == UNSUPPORTED_FORMAT)


def pair_companions(members: list[_Member], off: frozenset[str] = frozenset()) -> None:
    """Pair each waiting companion with the file of the same name in the same folder of the same archive.

    * A dBase table takes its memo and index files (``SALES.DBF`` + ``sales.fpt``, ADR-0025): a memo goes to its
      table, an index has nothing to read.
    * A copybook takes every data file of its name (``CUSTOMERS.CPY`` + ``CUSTOMERS.DAT``, ADR-0033): each is then
      parsed by the ``copybook`` parser, with the copybook as its memo file.

    A companion with no file is quarantined as the unsupported format it is, and so is a data file kept for a
    copybook that did not come. With the ``copybook`` family in ``off`` (ADR-0040), a copybook and its data files
    are all quarantined as ``PARSER_DISABLED``."""
    tables: dict[tuple[int | None, str, str], _Member] = {}
    data: dict[tuple[int | None, str, str], list[_Member]] = {}
    for m in members:
        folder, stem, _ = m.folder_and_name
        if m.outcome == PENDING and m.parser == DBF:
            tables.setdefault((m.parent, folder, stem), m)
        elif _data_file(m):
            data.setdefault((m.parent, folder, stem), []).append(m)
    for m in members:
        if m.outcome != WAITING:
            continue
        folder, stem, ext = m.folder_and_name
        key = (m.parent, folder, stem)
        if m.format == COPYBOOK:
            files = data.pop(key, [])  # a second copybook of the same name finds them taken
            if files and COPYBOOK in off:  # switched off (ADR-0040): neither it nor its files are read
                for f in (m, *files):
                    f.outcome, f.reason, f.parser = QUARANTINED, PARSER_DISABLED, None
                    if f.local is not None:
                        f.local.unlink(missing_ok=True)
                        f.local = None
                continue
            if files:
                m.outcome, m.reason, m.companion_of = COMPANION, None, files[0].n
                for f in files:
                    f.outcome, f.reason, f.parser, f.memo = PENDING, None, COPYBOOK, m
                continue  # its file is read with each of them
            m.outcome = QUARANTINED  # reason UNSUPPORTED_FORMAT, set when it was routed
        elif (table := tables.get(key)) is None:
            m.outcome = QUARANTINED
        else:
            m.outcome, m.reason, m.companion_of = COMPANION, None, table.n
            if ext in MEMO_EXTENSIONS and table.memo is None:
                table.memo = m
                continue  # its file is read with the table
        if m.local is not None:
            m.local.unlink(missing_ok=True)
            m.local = None
    for files in data.values():  # no copybook came for these: an unsupported file is not kept any longer
        for f in files:
            if f.outcome == QUARANTINED and f.local is not None:
                f.local.unlink(missing_ok=True)
                f.local = None


@dataclass
class _Tree:
    budget: Budget
    work: Path
    engine: str
    members: list[_Member] = field(default_factory=list)
    entries: int = 0
    bytes: int = 0
    links: int = 0
    damaged: int = 0
    depth: int = 0
    levels: int = 0
    scan_limits: set[str] = field(default_factory=set)
    root: dict[str, Any] | None = None  # an e-mail file's own messages table (ADR-0032)
    off: frozenset[str] = frozenset()  # parser families switched off in the panel (ADR-0040)

    def summary(self) -> dict[str, Any]:
        summary = {
            "version": ARCHIVE_VERSION,
            "entries": self.entries,
            "expanded_bytes": self.bytes,
            "depth": self.depth,
            "links": self.links,
            "damaged": self.damaged,
            "members": [m.report() for m in self.members],
        }
        if self.root is not None:
            summary["root"] = self.root
        return summary


class _QuarantineError(Exception):
    """The whole upload is quarantined: malware, a crossed limit, or an archive that cannot be read."""

    def __init__(self, reason: str, detail: str = "", signature: str | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.detail = detail
        self.signature = signature


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(MIB), b""):
            digest.update(block)
    return digest.hexdigest()


def renumber(src: Path, dst: Path, datasets: list[BronzeDataset], start: int) -> list[BronzeDataset]:
    """Move a member's datasets into ``dst`` under batch-wide numbers (``t001_…`` continues across members); one that
    brought a name of its own is a place in this archive like any other."""
    moved: list[BronzeDataset] = []
    for index, ds in enumerate(datasets, start=start):  # names were validated (bronze.dataset_name)
        if NUMBERED_RE.match(ds.dataset):
            name = _INDEX.sub(f"t{index:03d}", ds.dataset, count=1)
        else:
            name = f"t{index:03d}_{ds.dataset.replace('-', '_')}"
        (src / ds.dataset).rename(dst / name)
        moved.append(replace(ds, dataset=name))
    return moved


def nothing_found(members: list[dict[str, Any]]) -> tuple[str, str]:
    """Why an archive gave no dataset: the members' (parse report entries) one shared reason, or NO_TABLES_FOUND."""
    files = [m for m in members if m["outcome"] not in (EXPANDED, COMPANION)]
    if not files:
        return NO_TABLES_FOUND, "the archive holds no files"
    detail = f"no file in the archive gave a table ({len(files)} files)"
    reasons = {m["reason"] for m in files}
    if len(reasons) == 1:
        (only,) = reasons
        if only:
            return str(only), detail
    return NO_TABLES_FOUND, detail


def archive_outcome(
    summary: dict[str, Any],
    scan_limits: list[str],
    ok: bool,
    reason: str | None = None,
    detail: str = "",
    *,
    signature: str | None = None,
    stored: list[StoredDataset] | None = None,
    report_key: str | None = None,
    handed: int = 0,
    handover_key: str | None = None,
    queues: list[str] | None = None,
) -> ArchiveOutcome:
    """The counts the workflow keeps, from the parse report's ``archive`` section (``_Tree.summary``)."""
    members: list[dict[str, Any]] = summary["members"]
    outcomes = Counter(m["outcome"] for m in members)
    quarantined = Counter(m["reason"] or CORRUPT_FILE for m in members if m["outcome"] == QUARANTINED)
    unsupported = Counter(
        m["format"] or "unknown"
        for m in members
        if m["outcome"] == QUARANTINED and m["reason"] == UNSUPPORTED_FORMAT
    )
    too_large = Counter(
        m["format"] or "unknown"
        for m in members
        if m["outcome"] == QUARANTINED and m["reason"] == DATABASE_TOO_LARGE
    )
    items = stored or []
    return ArchiveOutcome(
        ok,
        reason,
        detail,
        entries=summary["entries"],
        members=len(members),
        archives=outcomes[EXPANDED],
        depth=summary["depth"],
        expanded_bytes=summary["expanded_bytes"],
        parsed=outcomes[PARSED],
        quarantined=dict(sorted(quarantined.items())),
        unsupported=dict(sorted(unsupported.items())),
        too_large=dict(sorted(too_large.items())),
        links=summary["links"],
        damaged=summary["damaged"],
        signature=signature,
        scan_limits=list(scan_limits),
        datasets=len(items),
        rows=sum(i.dataset.row_count for i in items),
        parts=sum(len(i.dataset.parts) for i in items),
        handed=handed,
        report_key=report_key,
        handover_key=handover_key,
        queues=list(queues or []),
    )


@dataclass
class ArchiveActivities:
    settings: ControlSettings
    db: Database
    s3: S3Client
    config: ConfigRegistry
    publisher: Publisher | None = None
    client: SandboxClient | None = None
    clamd: Clamd | None = None
    registry: Registry = field(default_factory=default_registry)
    # Tests run the sandbox in-process, where it cannot be isolated; production never turns this off.
    require_isolation: bool = True
    segment_bytes: int | None = None  # tests use small segments; production uses clamav_segment_mb
    read_size: int = READ_SIZE
    _client: SandboxClient = field(init=False)
    _clamd: Clamd = field(init=False)

    def __post_init__(self) -> None:
        self._client = self.client or SandboxClient(
            unix_socket(self.settings.parse_sandbox_socket), timeout=float(self.settings.parse_timeout_s)
        )
        self._clamd = self.clamd or Clamd(
            self.settings.clamav_host, self.settings.clamav_port, timeout=self.settings.clamav_timeout_s
        )

    def all(self) -> list[Any]:
        return [self.archive]

    @property
    def _segment(self) -> int:
        return self.segment_bytes or self.settings.clamav_segment_mb * MIB

    @activity.defn(name="ingest.archive")
    async def archive(self, inp: ParseInput) -> ArchiveOutcome:
        f = inp.landed
        up = f.upload
        context.tenant_id_var.set(up.tenant_id)
        await publish_status(self.publisher, up, "ingesting", "archive")
        filename = await self._filename(up)
        budget = await self._budget(f.size)
        async with keepalive():
            await ensure_isolated(self._client, self.require_isolation)
            try:
                engine = await self._clamd.version()
            except ScannerError as exc:
                raise scanner_failure(exc) from exc
            with tempfile.TemporaryDirectory(prefix="dcs-archive-") as tmp:
                tree = _Tree(budget, Path(tmp), engine, off=await parsers_off(self.config))
                chunks = s3_chunks(self.s3, self.settings.s3_bucket, f.landing_key, self.read_size)
                try:
                    await self._expand(tree, inp.sniff, f.size, chunks, None, filename)
                except _QuarantineError as stop:
                    return self._outcome(tree, False, stop.reason, stop.detail, signature=stop.signature)
                await publish_status(self.publisher, up, "ingesting", "parse")
                await asyncio.to_thread(pair_companions, tree.members, tree.off)
                extra = await upload_put_args(self.db, self.settings, self.config, up)
                stored = await self._parse_root(inp, tree, extra)
                stored = await self._parse_members(up, tree, extra, stored)
                handed = await self._hand_over(up, tree, extra)
                if handed:  # the other queues' workers finish the batch (ADR-0031, ADR-0034)
                    key = state_key(up.tenant_id, up.upload_id)
                    limits = sorted(tree.scan_limits)
                    state = state_bytes(up, stored, tree.summary(), limits, handed)
                    args = transient_args(extra)
                    await asyncio.to_thread(put_once, self.s3, self.settings.s3_bucket, key, state, args)
                    queues = list(dict.fromkeys(h.queue for h in handed))
                    return self._outcome(
                        tree, True, stored=stored, handed=len(handed), handover_key=key, queues=queues
                    )
                if not stored:
                    reason, detail = nothing_found([m.report() for m in tree.members])
                    return self._outcome(tree, False, reason, detail)
                key = report_key(up.tenant_id, up.source_id, up.sync_run_id)
                report = parse_report(up.sync_run_id, up.upload_id, ARCHIVE, stored, tree.summary())
                await asyncio.to_thread(put_once, self.s3, self.settings.s3_bucket, key, report, extra)
                return self._outcome(tree, True, stored=stored, report_key=key)

    # ---------------------------------------------------------------------------------------- expand
    async def _expand(
        self,
        tree: _Tree,
        sniffed: SniffResult,
        size: int,
        chunks: AsyncIterator[bytes],
        parent: _Member | None,
        filename: str,
    ) -> None:
        depth = (parent.depth if parent else 0) + 1
        if depth > tree.budget.depth:
            raise _QuarantineError(ARCHIVE_LIMIT_EXCEEDED, tree.budget.message(DEPTH))
        tree.levels += 1
        level = tree.work / f"level-{tree.levels:05d}"
        level.mkdir()
        limits = Limits(tree.budget.entries - tree.entries, tree.budget.bytes - tree.bytes)
        try:
            result = await self._client.expand(sniffed, size, chunks, level, limits)
        except SandboxError as exc:
            raise ApplicationError(str(exc), type="SandboxUnavailable") from exc
        if not result.ok or result.expansion is None:
            if result.reason == ARCHIVE_LIMIT_EXCEEDED:
                raise _QuarantineError(ARCHIVE_LIMIT_EXCEEDED, tree.budget.message(result.detail))
            if parent is None:
                raise _QuarantineError(result.reason or CORRUPT_FILE, result.detail)
            parent.outcome, parent.reason = QUARANTINED, result.reason  # an inner archive that cannot be read
            return
        expansion = result.expansion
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
            await self._inspect(tree, member, level / item.file, name)

    async def _inspect(self, tree: _Tree, member: _Member, local: Path, name: str) -> None:
        """Hash, scan, sniff and route one member; expand it if it is an archive itself."""
        member.sha256 = await asyncio.to_thread(_sha256, local)
        try:
            verdict = await scan_segments(
                self._clamd,
                member.size,
                self._segment,
                lambda start, end: file_chunks(local, start, end, self.read_size),
                tree.engine,
            )
        except ScannerError as exc:
            raise scanner_failure(exc) from exc
        tree.scan_limits.update(verdict.limits)
        if verdict.verdict == "infected":
            raise _QuarantineError(
                MALWARE_DETECTED, "a file in the archive carries malware", verdict.signature
            )
        sniffed = await asyncio.to_thread(sniff, FileSource(local), extension_of(name))
        member.format = sniffed.format
        route = route_decision(sniffed, self.registry, tree.off)
        if route.parser == ARCHIVE:
            member.outcome = EXPANDED
            chunks = file_chunks(local, size=self.read_size)
            await self._expand(tree, sniffed, member.size, chunks, member, "")
            if member.outcome == EXPANDED and sniffed.format in MESSAGE_FORMATS:
                # An attached e-mail or a PST's mailbox: its messages table is parsed with the other members.
                member.parser, member.sniff, member.local = MAIL_PARSER, sniffed, local
            else:
                await asyncio.to_thread(local.unlink)
        elif route.parser is not None and route.queue is not None:
            # Parsed by another queue's workers (documents and images: parse-docs; SQL dumps: restore): handed over
            # once the whole tree is expanded and clean and the rest is parsed (ADR-0031, ADR-0034). The main
            # sandbox never receives it.
            member.outcome, member.parser, member.sniff, member.local = HANDED, route.parser, sniffed, local
            member.queue = route.queue
        elif route.parser is not None:
            member.outcome, member.parser, member.sniff, member.local = PENDING, route.parser, sniffed, local
        elif route.reason == UNSUPPORTED_FORMAT and (
            sniffed.format == COPYBOOK or member.folder_and_name[2] in MEMO_EXTENSIONS | INDEX_EXTENSIONS
        ):
            member.outcome, member.reason, member.local = (
                WAITING,
                route.reason,
                local,
            )  # pair_companions decides
        elif route.reason == UNSUPPORTED_FORMAT and sniffed.format in DATA_FORMATS:
            # Quarantined unless a copybook of its name pairs with it: kept on disk until pairing.
            member.reason, member.sniff, member.local = route.reason, sniffed, local
        else:
            member.reason = route.reason
            await asyncio.to_thread(local.unlink)

    # ----------------------------------------------------------------------------------------- parse
    async def _parse_root(self, inp: ParseInput, tree: _Tree, extra: dict[str, Any]) -> list[StoredDataset]:
        """A received e-mail file's own messages table, first in the batch (ADR-0032); nothing for an archive."""
        f, sniffed = inp.landed, inp.sniff
        if sniffed.format not in MESSAGE_FORMATS:
            return []
        chunks = s3_chunks(self.s3, self.settings.s3_bucket, f.landing_key, self.read_size)
        items, reason = await self._parse_file(
            f.upload, tree, "root", MAIL_PARSER, sniffed, f.size, chunks, None, 1, extra
        )
        tree.root = {
            "format": sniffed.format,
            "parser": MAIL_PARSER,
            "datasets": len(items),
            "reason": reason,
        }
        return items

    async def _parse_members(
        self, up: IngestFileInput, tree: _Tree, extra: dict[str, Any], stored: list[StoredDataset]
    ) -> list[StoredDataset]:
        """Each routed member, and each e-mail member's messages table (it stays ``archive``)."""
        stored = list(stored)
        for member in tree.members:
            local, parser, sniffed = member.local, member.parser, member.sniff
            if (
                member.outcome not in (PENDING, EXPANDED)
                or local is None
                or parser is None
                or sniffed is None
            ):
                continue
            memo = member.memo
            companion = None
            if memo is not None and memo.local is not None:
                kind = COPYBOOK_MEMO if memo.format == COPYBOOK else memo.folder_and_name[2]
                companion = Memo(kind, memo.size, file_chunks(memo.local, size=self.read_size))
            chunks = file_chunks(local, size=self.read_size)
            items, reason = await self._parse_file(
                up,
                tree,
                f"{member.n:06d}",
                parser,
                sniffed,
                member.size,
                chunks,
                companion,
                len(stored) + 1,
                extra,
            )
            member.reason = reason
            if reason is None:
                stored += [replace(item, archive_member=member.path) for item in items]
                member.datasets = len(items)
            if member.outcome == PENDING:
                member.outcome = PARSED if reason is None else QUARANTINED
            local.unlink(missing_ok=True)
            member.local = None
        for member in tree.members:  # memo files and copybooks, once every file they go with is parsed
            if member.outcome == COMPANION and member.local is not None:
                member.local.unlink(missing_ok=True)
                member.local = None
        return stored

    async def _parse_file(
        self,
        up: IngestFileInput,
        tree: _Tree,
        label: str,
        parser: str,
        sniffed: SniffResult,
        size: int,
        chunks: AsyncIterator[bytes],
        companion: Memo | None,
        start: int,
        extra: dict[str, Any],
    ) -> tuple[list[StoredDataset], str | None]:
        """One file through the sandbox into Bronze, its datasets numbered from ``start``; or why it gave none."""
        out = tree.work / f"out-{label}"
        out.mkdir()
        try:
            try:
                result = await self._client.parse(parser, sniffed, size, chunks, out, companion)
            except SandboxError as exc:
                raise ApplicationError(str(exc), type="SandboxUnavailable") from exc
            if not result.ok:
                return [], result.reason or CORRUPT_FILE
            if not result.datasets:
                return [], NO_TABLES_FOUND
            staged = tree.work / f"bronze-{label}"
            staged.mkdir()
            try:
                datasets = renumber(out, staged, result.datasets, start)
                items = await asyncio.to_thread(
                    upload_bronze,
                    self.s3,
                    self.settings.s3_bucket,
                    staged,
                    datasets,
                    tenant_id=up.tenant_id,
                    source_id=up.source_id,
                    batch_id=up.sync_run_id,
                    extra=extra,
                )
            except BronzeOutputError as exc:
                raise ApplicationError(str(exc), type="BronzeOutputError") from exc
            finally:
                shutil.rmtree(staged, ignore_errors=True)
            return items, None
        finally:
            shutil.rmtree(out, ignore_errors=True)

    async def _hand_over(self, up: IngestFileInput, tree: _Tree, extra: dict[str, Any]) -> list[Handed]:
        """Write each handed member to the tenant's handover area (``handover``); a retry finds them written."""
        handed: list[Handed] = []
        for member in tree.members:
            local, parser, sniffed, sha256 = member.local, member.parser, member.sniff, member.sha256
            if (
                member.outcome != HANDED
                or local is None
                or parser is None
                or sniffed is None
                or sha256 is None
            ):
                continue
            key = member_key(up.tenant_id, up.upload_id, member.n)
            await asyncio.to_thread(put_member, self.s3, self.settings.s3_bucket, local, key, sha256, extra)
            local.unlink(missing_ok=True)
            member.local = None
            queue = member.queue or PARSE_DOCS_TASK_QUEUE
            handed.append(Handed(member.n, key, parser, member.size, sha256, sniffed, queue))
        return handed

    # --------------------------------------------------------------------------------------- helpers
    async def _filename(self, up: IngestFileInput) -> str:
        """Read here, from the database: names a bare ``.gz`` member, never travels through Temporal."""
        async with self.db.platform_tx() as s:
            filename = (
                await s.execute(
                    select(Upload.filename).where(
                        Upload.id == uuid.UUID(up.upload_id), Upload.org_id == uuid.UUID(up.org_id)
                    )
                )
            ).scalar_one_or_none()
        if filename is None:
            raise ApplicationError("upload not found", non_retryable=True)
        return filename

    async def _budget(self, root_size: int) -> Budget:
        depth = await self.config.get_int("wheels.archive_max_depth")
        entries = await self.config.get_int("wheels.archive_max_entries")
        ratio = await self.config.get_int("wheels.archive_max_ratio")
        gigabytes = await self.config.get_int("wheels.archive_max_expanded_gb")
        size_cap = gigabytes * GIB
        ratio_cap = max(ratio * root_size, RATIO_FREE_BYTES)
        return Budget(depth, entries, min(size_cap, ratio_cap), ratio, gigabytes, ratio_cap < size_cap)

    @staticmethod
    def _outcome(
        tree: _Tree,
        ok: bool,
        reason: str | None = None,
        detail: str = "",
        *,
        signature: str | None = None,
        stored: list[StoredDataset] | None = None,
        report_key: str | None = None,
        handed: int = 0,
        handover_key: str | None = None,
        queues: list[str] | None = None,
    ) -> ArchiveOutcome:
        return archive_outcome(
            tree.summary(),
            sorted(tree.scan_limits),
            ok,
            reason,
            detail,
            signature=signature,
            stored=stored,
            report_key=report_key,
            handed=handed,
            handover_key=handover_key,
            queues=queues,
        )

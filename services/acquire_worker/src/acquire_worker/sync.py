"""One sync's reading (ADR-0117 §3): the connector's check, then each chosen stream into a landing file and Bronze
tables on local disk. Blocking (requests): the extract activity runs it in a thread and heartbeats meanwhile.

Streams are read one after another, each with a Bronze writer of its own, so a stream that fails (the vendor
refused, a page was not what the API documents, Bronze's limits) leaves nothing in the batch and the others whole;
its cursor stays where it was and the next sync reads it again. A stream with no new record lands nothing. A stream
read (or found empty) is handed to ``keep`` at once, which stores and checkpoints it (ADR-0126); its local files go
then. Each
table's dataset is named after it (``orders``, ``orders-lines``), the same in every batch whatever else the batch
holds: core IDs are made from it (ADR-0119).

A webhook micro-batch (``read_events``, ADR-0127) asks no vendor: its streams' records come from the events the
extract verified, each event's body landing as a page of every stream it fills, and no cursor moves.
"""

from __future__ import annotations

import shutil
import threading
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

import requests

from acquire_worker.contracts import StreamOutcome
from dcs_connector_sdk.bronze import ROWS_PER_PART, BronzeError, BronzeTable, BronzeWriter
from dcs_connector_sdk.landing import SUFFIX, LandingFile, LandingWriter
from dcs_connector_sdk.rest import ConnectorError
from dcs_connector_sdk.state import StreamState
from dcs_connector_sdk.types import (
    CheckResult,
    Event,
    Page,
    RecordBatch,
    ResolvedConfig,
    StateCheckpoint,
    StreamSelection,
)


class StoppedError(Exception):
    """The activity was cancelled: the reading stops at the next page."""


@dataclass
class Progress:
    """What the reading thread has done, for the activity's heartbeats (names, IDs and counts only): the stream it
    reads, its pages and records so far, the attempt's batch, and the streams stored and where (``done``: stream →
    batch, the checkpoints a retried attempt resumes from)."""

    stream: str = ""
    pages: int = 0
    records: int = 0
    batch_id: str = ""
    done: dict[str, str] = field(default_factory=dict)
    stop: threading.Event = field(default_factory=threading.Event)

    def details(self) -> dict[str, Any]:
        return {
            "stream": self.stream,
            "pages": self.pages,
            "records": self.records,
            "batch_id": self.batch_id,
            "done": dict(self.done),
        }


@dataclass(frozen=True)
class StreamRead:
    outcome: StreamOutcome
    landing: LandingFile | None = None
    tables: list[BronzeTable] = field(default_factory=list)
    state: StreamState | None = None
    out: Path | None = None  # where the tables' parts are: ``out/<dataset>/part-NNNNN.parquet``


class Connector(Protocol):
    """What a sync reads from: a connector of the SDK's, or a paired machine's answers (``tables.Answers``)."""

    @property
    def id(self) -> str: ...
    @property
    def version(self) -> str: ...
    def check(self, cfg: ResolvedConfig) -> CheckResult: ...
    def read(
        self, cfg: ResolvedConfig, streams: Sequence[StreamSelection], state: Mapping[str, StreamState]
    ) -> Iterator[Event]: ...


@dataclass(frozen=True)
class Reading:
    check: CheckResult
    streams: list[StreamRead]


def read_source(
    connector: Connector,
    cfg: ResolvedConfig,
    chosen: Sequence[StreamSelection],
    states: Mapping[str, StreamState],
    work: Path,
    progress: Progress,
    *,
    rows_per_part: int = ROWS_PER_PART,
    keep: Callable[[StreamRead], None] | None = None,
) -> Reading:
    """Check, then read every chosen stream into ``work``, handing each that is not failed to ``keep`` (whose
    errors end the reading). Raises ``StoppedError`` when ``progress.stop`` is set."""
    try:
        check = connector.check(cfg)
    except requests.RequestException:  # a redirect loop, a URL the vendor made up: the vendor's fault
        check = CheckResult(False, "vendor_error")
    if not check.ok:
        return Reading(check, [])
    reads: list[StreamRead] = []
    for n, selection in enumerate(chosen, start=1):
        if progress.stop.is_set():
            raise StoppedError
        place = work / f"s{n:03d}"
        read = read_stream(connector, cfg, selection, states, place, progress, rows_per_part)
        if keep is not None and read.outcome.status != "failed":
            keep(read)
            shutil.rmtree(place, ignore_errors=True)  # stored: the disk is the next stream's
        reads.append(read)
    return Reading(check, reads)


def read_stream(
    connector: Connector,
    cfg: ResolvedConfig,
    selection: StreamSelection,
    states: Mapping[str, StreamState],
    work: Path,
    progress: Progress,
    rows_per_part: int = ROWS_PER_PART,
) -> StreamRead:
    name = selection.name
    (work / "out").mkdir(parents=True)
    writer = BronzeWriter(work / "spill", parser=f"{connector.id}/{connector.version}")
    landing = LandingWriter(work / f"{name}{SUFFIX}")
    pages = records = 0
    logs: Counter[str] = Counter()
    state: StreamState | None = None
    progress.stream, progress.pages, progress.records = name, 0, 0

    def failed(reason: str) -> StreamRead:
        return StreamRead(StreamOutcome(name, "failed", pages, records, reason=reason, logs=dict(logs)))

    try:
        with landing:
            for event in connector.read(cfg, [selection], states):
                if progress.stop.is_set():
                    raise StoppedError
                if isinstance(event, RecordBatch):
                    pages += 1
                    if event.page is not None:
                        landing.write(event.page)
                    page = event.page.sequence if event.page is not None else pages
                    writer.add(name, event.records, page=page, positions=event.positions)
                    records += len(event.records)
                    progress.pages, progress.records = pages, records
                elif isinstance(event, StateCheckpoint):
                    state = event.state
                else:
                    logs[event.code] += event.count or 1
        landed = landing.close()
        tables = writer.finish(work / "out", rows_per_part=rows_per_part) if records else []
    except ConnectorError as exc:
        return failed(exc.reason)
    except requests.RequestException:
        return failed("vendor_error")
    except BronzeError as exc:
        return failed(exc.reason.lower())  # structure_too_complex, too_many_columns
    if not tables:  # nothing new, or records without a single value
        return StreamRead(StreamOutcome(name, "empty", pages, records, logs=dict(logs)), state=state)
    outcome = StreamOutcome(name, "read", pages, records, len(tables), logs=dict(logs))
    return StreamRead(outcome, landed, tables, state, work / "out")


@dataclass(frozen=True)
class Webhook:
    """A verified webhook: its body as received, its content type, its records by stream and when the vendor says it
    happened."""

    body: bytes = field(repr=False)
    content_type: str
    records: Mapping[str, Sequence[Mapping[str, Any]]] = field(repr=False)
    at: datetime


def read_events(
    events: Sequence[Webhook],
    chosen: Sequence[StreamSelection],
    work: Path,
    progress: Progress,
    *,
    parser: str,
    rows_per_part: int = ROWS_PER_PART,
    keep: Callable[[StreamRead], None] | None = None,
) -> Reading:
    """Each chosen stream's records from the verified ``events`` into ``work``, handing each that is not failed to
    ``keep``, as ``read_source`` does; raises ``StoppedError`` when ``progress.stop`` is set."""
    reads: list[StreamRead] = []
    for n, selection in enumerate(chosen, start=1):
        if progress.stop.is_set():
            raise StoppedError
        place = work / f"s{n:03d}"
        read = _events_stream(events, selection.name, place, progress, parser, rows_per_part)
        if keep is not None and read.outcome.status != "failed":
            keep(read)
            shutil.rmtree(place, ignore_errors=True)
        reads.append(read)
    return Reading(CheckResult(True), reads)


def _events_stream(
    events: Sequence[Webhook], name: str, work: Path, progress: Progress, parser: str, rows_per_part: int
) -> StreamRead:
    (work / "out").mkdir(parents=True)
    writer = BronzeWriter(work / "spill", parser=parser)
    landing = LandingWriter(work / f"{name}{SUFFIX}")
    pages = records = 0
    progress.stream, progress.pages, progress.records = name, 0, 0
    try:
        with landing:
            for event in events:
                found = event.records.get(name)
                if not found:
                    continue
                pages += 1
                landing.write(Page(name, pages, 200, event.content_type, event.body))
                writer.add(name, list(found), page=pages)
                records += len(found)
                progress.pages, progress.records = pages, records
        landed = landing.close()
        tables = writer.finish(work / "out", rows_per_part=rows_per_part) if records else []
    except BronzeError as exc:
        return StreamRead(StreamOutcome(name, "failed", pages, records, reason=exc.reason.lower()))
    if not tables:
        return StreamRead(StreamOutcome(name, "empty", pages, records))
    return StreamRead(
        StreamOutcome(name, "read", pages, records, len(tables)), landed, tables, None, work / "out"
    )

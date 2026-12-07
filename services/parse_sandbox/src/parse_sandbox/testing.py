"""Parsers for the sandbox's own tests (``DCS_SANDBOX_REGISTRY=parse_sandbox.testing:registry``; never set in a
deployment). They misbehave on purpose: crash, hang, leak, hog memory, and report what the job process can reach.
``documents_registry`` stands in for the parse-docs sandbox's parsers, which need the parse-docs image.

``serving`` runs a sandbox handler on loopback TCP for tests on any machine (the deployment uses a Unix socket)."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any

from python_calamine import CalamineWorkbook

from parse_sandbox import selfcheck
from parse_worker.contracts import SniffResult
from parse_worker.formats import (
    ExtractedTable,
    ParseError,
    ParseSource,
    Registry,
    TableMeta,
    record_batches,
    row_locator,
)
from parse_worker.sandbox_client import SandboxClient
from parse_worker.sandbox_protocol import CHUNK
from parse_worker.testing import Sheet, make_xls


class _TestParser:
    name = ""
    version = "1"
    formats = frozenset({"text"})

    def detect(self, sniff: SniffResult) -> float:
        return 1.0

    def parse(self, source: ParseSource) -> Iterator[ExtractedTable]:
        raise NotImplementedError


class LinesParser(_TestParser):
    """One table, one row per line of the file."""

    name = "lines"

    def parse(self, source: ParseSource) -> Iterator[ExtractedTable]:
        meta = TableMeta.from_headers("lines", {"file": "input"}, ["line"])

        def rows() -> Iterator[tuple[list[str | None], str]]:
            with source.path.open(encoding="utf-8") as fh:
                for n, line in enumerate(fh, start=1):
                    yield [line.rstrip("\n")], row_locator(line=n)

        yield ExtractedTable(meta, record_batches(meta.columns, rows()))


class ProbeParser(_TestParser):
    """Reports, as rows, what the job process itself can do (network, user, limits, writable root)."""

    name = "probe"

    def parse(self, source: ParseSource) -> Iterator[ExtractedTable]:
        found: dict[str, Any] = selfcheck.facts(source.path.parent)
        meta = TableMeta.from_headers("facts", {"probe": 1}, ["fact", "value"])
        rows = [([k, json.dumps(v)], row_locator(fact=k)) for k, v in sorted(found.items())]
        yield ExtractedTable(meta, record_batches(meta.columns, rows))


class EnvironmentParser(_TestParser):
    """Reports the job process's environment names, temporary directory, home, open-file limit and OCR languages."""

    name = "environment"

    def parse(self, source: ParseSource) -> Iterator[ExtractedTable]:
        tmp = Path(tempfile.gettempdir()).resolve()
        open_files: int | None = None
        if sys.platform == "linux":
            import resource

            open_files = resource.getrlimit(resource.RLIMIT_NOFILE)[0]
        found = {
            "names": sorted(os.environ),
            "tmp_in_job": tmp.parent == source.path.parent.resolve(),
            "home_is_tmp": Path(os.environ.get("HOME", "")).resolve() == tmp,
            "passed": os.environ.get("DCS_TEST_PASSED"),
            "open_files": open_files,
            "ocr": list(source.ocr_languages),
        }
        meta = TableMeta.from_headers("environment", {"probe": 1}, ["fact", "value"])
        rows = [([k, json.dumps(v)], row_locator(fact=k)) for k, v in sorted(found.items())]
        yield ExtractedTable(meta, record_batches(meta.columns, rows))


class FailParser(_TestParser):
    name = "fail"

    def parse(self, source: ParseSource) -> Iterator[ExtractedTable]:
        raise ParseError("CORRUPT_FILE", "broken at record 3")


class NothingParser(_TestParser):
    """Reads the file and finds no table in it."""

    name = "nothing"

    def parse(self, source: ParseSource) -> Iterator[ExtractedTable]:
        yield from ()


class CrashParser(_TestParser):
    name = "crash"

    def parse(self, source: ParseSource) -> Iterator[ExtractedTable]:
        os._exit(7)


class SlowParser(_TestParser):
    name = "slow"

    def parse(self, source: ParseSource) -> Iterator[ExtractedTable]:
        time.sleep(120)
        raise AssertionError("not reached")


class BuggyParser(_TestParser):
    """Fails with a message quoting the file's content; only the exception type may leave the sandbox."""

    name = "buggy"

    def parse(self, source: ParseSource) -> Iterator[ExtractedTable]:
        raise ValueError("could not convert 'Asha Verma, 9876543210' to a number")


class PanicParser(_TestParser):
    """Reads cut-off copies of a legacy workbook with calamine until its Rust code panics: pyo3's
    ``PanicException`` is a ``BaseException``, which ``except Exception`` does not catch."""

    name = "panic"

    def parse(self, source: ParseSource) -> Iterator[ExtractedTable]:
        data = make_xls([Sheet("Members", [["Members"], ["id", "name"], [1, "Asha"]], merges=[(0, 0, 0, 1)])])
        cut_off = source.path.parent / "cut.xls"
        for cut in range(0, len(data), 16):
            cut_off.write_bytes(data[:cut])
            with suppress(Exception):  # most cuts are plain errors
                book = CalamineWorkbook.from_path(str(cut_off))
                for info in book.sheets_metadata:
                    list(book.get_sheet_by_name(info.name).iter_rows())
        raise AssertionError("calamine no longer panics on a cut-off workbook: find another panic")


class HogParser(_TestParser):
    name = "hog"

    def parse(self, source: ParseSource) -> Iterator[ExtractedTable]:
        if selfcheck.facts(None)["address_space_limit"] is None:  # never exhaust a developer machine
            raise RuntimeError("the hog parser runs only under an address-space limit")
        hoard = [bytearray(64 * 1024 * 1024) for _ in range(1024)]  # 64 GiB: far beyond any job limit
        raise AssertionError(f"not reached ({len(hoard)})")


def registry() -> Registry:
    return Registry(
        [
            LinesParser(),
            ProbeParser(),
            EnvironmentParser(),
            FailParser(),
            NothingParser(),
            CrashParser(),
            SlowParser(),
            BuggyParser(),
            PanicParser(),
            HogParser(),
        ]
    )


class StandInDocuments(_TestParser):
    """Stands in for the parse-docs image's documents parser, whose Docling is not in the workspace: a ``text`` table
    of one block naming the file's size and the OCR languages the job was given (ADR-0040). A file holding
    ``%%DAMAGED`` is corrupt."""

    name = "documents"
    formats = frozenset({"pdf"})

    def parse(self, source: ParseSource) -> Iterator[ExtractedTable]:
        data = source.path.read_bytes()
        if b"%%DAMAGED" in data:
            raise ParseError("CORRUPT_FILE", "the stand-in cannot read it")
        meta = TableMeta.from_headers("text", {"content": "text"}, ["page", "kind", "level", "text"])
        ocr = "+".join(source.ocr_languages) or "default"
        rows = [(["1", "text", None, f"{len(data)} bytes, OCR {ocr}"], row_locator(page=1, block=1))]
        yield ExtractedTable(meta, record_batches(meta.columns, rows))


class StandInImages(StandInDocuments):
    """Stands in for the images parser (ADR-0030)."""

    name = "images"
    formats = frozenset({"png", "jpeg"})


def documents_registry() -> Registry:
    """The parse-docs sandbox's parsers, as stand-ins (``parse_sandbox.testing:documents_registry``)."""
    return Registry([StandInDocuments(), StandInImages()])


Handler = Callable[[asyncio.StreamReader, asyncio.StreamWriter], Awaitable[None]]


@asynccontextmanager
async def serving(handler: Handler, *, job_timeout: float = 60) -> AsyncIterator[SandboxClient]:
    listener = await asyncio.start_server(handler, "127.0.0.1", 0, limit=CHUNK)
    port = listener.sockets[0].getsockname()[1]

    async def connect() -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        return await asyncio.open_connection("127.0.0.1", port, limit=CHUNK)

    try:
        yield SandboxClient(connect, timeout=job_timeout)
    finally:
        listener.close()
        await listener.wait_closed()

"""Parsers for the sandbox's own tests (``DCS_SANDBOX_REGISTRY=parse_sandbox.testing:registry``; never set in a
deployment). They misbehave on purpose: crash, hang, leak, hog memory, and report what the job process can reach."""

from __future__ import annotations

import json
import os
import time
from collections.abc import Iterator
from typing import Any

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


class FailParser(_TestParser):
    name = "fail"

    def parse(self, source: ParseSource) -> Iterator[ExtractedTable]:
        raise ParseError("CORRUPT_FILE", "broken at record 3")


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


class HogParser(_TestParser):
    name = "hog"

    def parse(self, source: ParseSource) -> Iterator[ExtractedTable]:
        if selfcheck.facts(None)["address_space_limit"] is None:  # never exhaust a developer machine
            raise RuntimeError("the hog parser runs only under an address-space limit")
        hoard = [bytearray(64 * 1024 * 1024) for _ in range(1024)]  # 64 GiB: far beyond any job limit
        raise AssertionError(f"not reached ({len(hoard)})")


def registry() -> Registry:
    return Registry(
        [LinesParser(), ProbeParser(), FailParser(), CrashParser(), SlowParser(), BuggyParser(), HogParser()]
    )

"""parse-worker's side of the sandbox job protocol (P1-T3b, ``sandbox_protocol``).

``SandboxClient.parse`` streams one file into the sandbox and stores the Bronze parts it sends back under a local
directory, ready for ``bronze_store.upload_bronze`` (which hashes them again). ``SandboxClient.expand`` does the same
for one level of an archive and its members (ADR-0024). Nothing the sandbox sends is trusted: descriptions are
validated, file names are checked before any path is built, and the total output is capped.
"""

from __future__ import annotations

import asyncio
import contextlib
import sys
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from parse_worker.contracts import SniffResult
from parse_worker.formats.archive import Expansion, InvalidExpansionError, Limits, expansion_from_dict
from parse_worker.formats.bronze import BronzeDataset, InvalidDescriptionError, dataset_from_dict
from parse_worker.sandbox_protocol import CHUNK, MEMO_KINDS, ProtocolError, read_frame, write_frame

Connect = Callable[[], Awaitable[tuple[asyncio.StreamReader, asyncio.StreamWriter]]]

# Parquet (zstd) is rarely larger than its source; the floor covers small spreadsheets that expand.
OUTPUT_FACTOR = 8
OUTPUT_FLOOR = 256 * 1024 * 1024


def unix_socket(path: str) -> Connect:
    async def connect() -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        if sys.platform == "win32":
            raise OSError("Unix sockets are not available on Windows; the sandbox runs on Linux")
        else:
            return await asyncio.open_unix_connection(path, limit=CHUNK)

    return connect


class SandboxError(Exception):
    """The sandbox is unreachable or broke the protocol (retryable infrastructure trouble)."""


@dataclass(frozen=True)
class Memo:
    """A file read with the one parsed, sent after it: a dBase/FoxPro table's memo file (``kind``: ``fpt`` or
    ``dbt``, P1-T6a) or a fixed-width file's copybook (``cpy``, P1-T7d)."""

    kind: str
    size: int
    chunks: AsyncIterator[bytes]


@dataclass(frozen=True)
class SandboxResult:
    """``ok`` with the datasets written under ``out_dir``, or a quarantine ``reason`` from the parser/sandbox."""

    ok: bool
    datasets: list[BronzeDataset] = field(default_factory=list)
    reason: str | None = None
    detail: str = ""


@dataclass(frozen=True)
class ExpandResult:
    """``ok`` with the members written under ``out_dir``, or why the archive cannot be expanded."""

    ok: bool
    expansion: Expansion | None = None
    reason: str | None = None
    detail: str = ""


class SandboxClient:
    def __init__(self, connect: Connect, *, timeout: float = 3600.0) -> None:
        self._connect = connect
        self._timeout = timeout

    async def _open(self) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        try:
            return await asyncio.wait_for(self._connect(), 30)
        except (OSError, TimeoutError) as exc:
            raise SandboxError(f"parse sandbox unreachable ({type(exc).__name__})") from exc

    async def selfcheck(self) -> dict[str, Any]:
        reader, writer = await self._open()
        try:
            await write_frame(writer, {"op": "selfcheck"})
            return await asyncio.wait_for(read_frame(reader), 60)
        except (ProtocolError, OSError, TimeoutError) as exc:
            raise SandboxError(f"selfcheck failed ({type(exc).__name__})") from exc
        finally:
            await _close(writer)

    async def parse(
        self,
        parser: str,
        sniff: SniffResult,
        size: int,
        chunks: AsyncIterator[bytes],
        out_dir: Path,
        memo: Memo | None = None,
        ocr: Sequence[str] = (),
    ) -> SandboxResult:
        """``ocr``: the Tesseract languages for a documents or images job (panel ``wheels.ocr_languages``, ADR-0040);
        empty leaves the sandbox's own default."""
        if memo is not None and memo.kind not in MEMO_KINDS:
            raise ValueError(f"unknown memo kind {memo.kind!r}")
        reader, writer = await self._open()
        try:
            return await asyncio.wait_for(
                self._parse(reader, writer, parser, sniff, size, chunks, out_dir, memo, ocr), self._timeout
            )
        except (ProtocolError, OSError, InvalidDescriptionError) as exc:
            raise SandboxError(f"parse job failed ({type(exc).__name__}: {exc})") from exc
        finally:
            for stream in (chunks, memo.chunks if memo is not None else None):
                with contextlib.suppress(Exception):
                    await stream.aclose()  # type: ignore[union-attr]
            await _close(writer)

    async def expand(
        self, sniff: SniffResult, size: int, chunks: AsyncIterator[bytes], out_dir: Path, limits: Limits
    ) -> ExpandResult:
        reader, writer = await self._open()
        try:
            return await asyncio.wait_for(
                self._expand(reader, writer, sniff, size, chunks, out_dir, limits), self._timeout
            )
        except (ProtocolError, OSError, InvalidExpansionError) as exc:
            raise SandboxError(f"expand job failed ({type(exc).__name__}: {exc})") from exc
        finally:
            with contextlib.suppress(Exception):
                await chunks.aclose()  # type: ignore[attr-defined]
            await _close(writer)

    async def _expand(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        sniff: SniffResult,
        size: int,
        chunks: AsyncIterator[bytes],
        out_dir: Path,
        limits: Limits,
    ) -> ExpandResult:
        header = {
            "op": "expand",
            "sniff": _sniff_doc(sniff),
            "size": size,
            "limits": {"entries": limits.entries, "bytes": limits.bytes},
        }
        reply = await _request(reader, writer, header, size, chunks)
        if reply.get("ok") is not True:
            reason, detail = _failure_of(reply)
            return ExpandResult(False, reason=reason, detail=detail)
        expansion = expansion_from_dict(reply.get("expansion"), limits)
        for member in expansion.members:
            if member.file is not None:  # names validated by expansion_from_dict
                await _receive(reader, out_dir / member.file, member.size)
        return ExpandResult(True, expansion)

    async def _parse(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        parser: str,
        sniff: SniffResult,
        size: int,
        chunks: AsyncIterator[bytes],
        out_dir: Path,
        memo: Memo | None,
        ocr: Sequence[str],
    ) -> SandboxResult:
        header: dict[str, Any] = {"op": "parse", "parser": parser, "sniff": _sniff_doc(sniff), "size": size}
        if ocr:
            header["ocr"] = list(ocr)
        then: list[tuple[int, AsyncIterator[bytes]]] = []
        if memo is not None:
            header["memo"] = {"kind": memo.kind, "size": memo.size}
            then.append((memo.size, memo.chunks))
        reply = await _request(reader, writer, header, size, chunks, then)
        if reply.get("ok") is not True:
            return _failure(reply)
        raw = reply.get("datasets")
        if not isinstance(raw, list):
            raise ProtocolError("reply without datasets")
        datasets = [dataset_from_dict(item) for item in raw]
        if len({ds.dataset for ds in datasets}) != len(datasets):
            raise ProtocolError("duplicate dataset names")
        budget = max(size * OUTPUT_FACTOR, OUTPUT_FLOOR)
        if sum(p.bytes for ds in datasets for p in ds.parts) > budget:
            raise ProtocolError("the sandbox's output exceeds its budget")
        for ds in datasets:
            directory = out_dir / ds.dataset  # names validated by dataset_from_dict
            directory.mkdir(parents=True)
            for part in ds.parts:
                await _receive(reader, directory / part.file, part.bytes)
        return SandboxResult(True, datasets)


def _sniff_doc(sniff: SniffResult) -> dict[str, Any]:
    return {
        "format": sniff.format,
        "mime": sniff.mime,
        "extension": sniff.extension,
        "encoding": sniff.encoding,
        "flags": list(sniff.flags),
    }


async def _request(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    header: dict[str, Any],
    size: int,
    chunks: AsyncIterator[bytes],
    then: list[tuple[int, AsyncIterator[bytes]]] | None = None,
) -> dict[str, Any]:
    """Send the request and, once the sandbox is ready, the file (and any companion files after it, in order);
    return its reply (or its refusal)."""
    await write_frame(writer, header)
    ready = await read_frame(reader)
    if not ready.get("ready"):
        return ready
    for expected, stream in [(size, chunks), *(then or [])]:
        sent = 0
        async for chunk in stream:
            sent += len(chunk)
            if sent > expected:
                raise ProtocolError("the file is larger than declared")
            writer.write(chunk)
            await writer.drain()
        if sent != expected:
            raise ProtocolError("the file is smaller than declared")
    return await read_frame(reader)


async def _receive(reader: asyncio.StreamReader, path: Path, length: int) -> None:
    remaining = length
    with path.open("wb") as fh:
        while remaining:
            try:
                block = await reader.readexactly(min(CHUNK, remaining))
            except asyncio.IncompleteReadError as exc:
                raise ProtocolError("connection closed in the middle of a part") from exc
            fh.write(block)
            remaining -= len(block)


def _failure_of(reply: dict[str, Any]) -> tuple[str, str]:
    reason, detail = reply.get("reason"), reply.get("detail", "")
    if not isinstance(reason, str) or not reason or not isinstance(detail, str):
        raise ProtocolError("malformed failure reply")
    return reason[:64], detail[:500]


def _failure(reply: dict[str, Any]) -> SandboxResult:
    reason, detail = _failure_of(reply)
    return SandboxResult(False, reason=reason, detail=detail)


async def _close(writer: asyncio.StreamWriter) -> None:
    writer.close()
    with contextlib.suppress(Exception):
        await writer.wait_closed()

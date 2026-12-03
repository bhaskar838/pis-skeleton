"""parse-worker's side of the sandbox job protocol (P1-T3b, ``sandbox_protocol``).

``SandboxClient.parse`` streams one file into the sandbox and stores the Bronze parts it sends back under a local
directory, ready for ``bronze_store.upload_bronze`` (which hashes them again). Nothing the sandbox sends is trusted:
descriptions are validated, part names are checked before any path is built, and the total output is capped.
"""

from __future__ import annotations

import asyncio
import contextlib
import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from parse_worker.contracts import SniffResult
from parse_worker.formats.bronze import BronzeDataset, InvalidDescriptionError, dataset_from_dict
from parse_worker.sandbox_protocol import CHUNK, ProtocolError, read_frame, write_frame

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
class SandboxResult:
    """``ok`` with the datasets written under ``out_dir``, or a quarantine ``reason`` from the parser/sandbox."""

    ok: bool
    datasets: list[BronzeDataset] = field(default_factory=list)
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
    ) -> SandboxResult:
        reader, writer = await self._open()
        try:
            return await asyncio.wait_for(
                self._parse(reader, writer, parser, sniff, size, chunks, out_dir), self._timeout
            )
        except (ProtocolError, OSError, InvalidDescriptionError) as exc:
            raise SandboxError(f"parse job failed ({type(exc).__name__}: {exc})") from exc
        finally:
            with contextlib.suppress(Exception):
                await chunks.aclose()  # type: ignore[attr-defined]
            await _close(writer)

    async def _parse(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        parser: str,
        sniff: SniffResult,
        size: int,
        chunks: AsyncIterator[bytes],
        out_dir: Path,
    ) -> SandboxResult:
        sniff_doc = {
            "format": sniff.format,
            "mime": sniff.mime,
            "extension": sniff.extension,
            "encoding": sniff.encoding,
            "flags": list(sniff.flags),
        }
        await write_frame(writer, {"op": "parse", "parser": parser, "sniff": sniff_doc, "size": size})
        ready = await read_frame(reader)
        if not ready.get("ready"):
            return _failure(ready)
        sent = 0
        async for chunk in chunks:
            sent += len(chunk)
            if sent > size:
                raise ProtocolError("the file is larger than declared")
            writer.write(chunk)
            await writer.drain()
        if sent != size:
            raise ProtocolError("the file is smaller than declared")

        reply = await read_frame(reader)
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


def _failure(reply: dict[str, Any]) -> SandboxResult:
    reason, detail = reply.get("reason"), reply.get("detail", "")
    if not isinstance(reason, str) or not reason or not isinstance(detail, str):
        raise ProtocolError("malformed failure reply")
    return SandboxResult(False, reason=reason[:64], detail=detail[:500])


async def _close(writer: asyncio.StreamWriter) -> None:
    writer.close()
    with contextlib.suppress(Exception):
        await writer.wait_closed()

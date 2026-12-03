"""clamd client for the virus scan step (P1-T2b, ADR-0015). Pure protocol code: no S3, no database.

clamd's INSTREAM command: send ``zINSTREAM\\0``, then chunks framed as a 4-byte big-endian length followed by the
bytes, then a zero length. The reply is one NUL-terminated line: ``stream: OK``, ``stream: <signature> FOUND`` or
``<message> ERROR``. clamd spools the stream to disk and closes the connection once it passes ``StreamMaxLength``.

Uploads reach 20 GB, far above what clamd can take in one stream, so a file larger than one segment is scanned as
consecutive segments that overlap by ``OVERLAP`` bytes; a signature that crosses a segment boundary is still seen
whole. Each segment is scanned as raw bytes, so clamd's format-aware checks only see the file as a whole when it fits
in one segment (archive members are scanned again on their own when archives are expanded, P1-T8a).
"""

from __future__ import annotations

import asyncio
import contextlib
import struct
from collections.abc import AsyncIterable
from dataclasses import dataclass

MIB = 1024 * 1024
OVERLAP = MIB  # far longer than any byte signature
FRAME = MIB  # bytes per INSTREAM chunk
LIMITS_PREFIX = "Heuristics.Limits.Exceeded."
_CONNECT_TIMEOUT_S = 10.0


class ScannerError(Exception):
    """clamd is unreachable or answered with an error: worth retrying."""


class ScanLimitError(ScannerError):
    """The stream passed clamd's StreamMaxLength: the segment setting and clamd's limits disagree."""


@dataclass(frozen=True)
class Reply:
    signature: str | None  # None: clean

    @property
    def infected(self) -> bool:
        return self.signature is not None and not self.limit_only

    @property
    def limit_only(self) -> bool:
        """clamd skipped part of the stream (AlertExceedsMax); not a malware finding."""
        return self.signature is not None and self.signature.startswith(LIMITS_PREFIX)


def parse_reply(raw: str) -> Reply:
    line = raw.strip("\0\r\n ")
    if line.endswith(" FOUND"):
        body = line[: -len(" FOUND")]
        signature = body.split(": ", 1)[1] if ": " in body else body
        return Reply(signature.strip() or "unknown")
    if line.endswith(" OK") or line == "OK":
        return Reply(None)
    if "size limit exceeded" in line.lower():
        raise ScanLimitError(line)
    if line.endswith("ERROR"):
        raise ScannerError(line)
    raise ScannerError(f"unexpected clamd reply: {line[:200]!r}")


def segments(size: int, segment: int, overlap: int = OVERLAP) -> list[tuple[int, int]]:
    """Byte ranges ``[start, end)`` that cover ``size`` bytes; each is at most ``segment + overlap`` long."""
    if segment <= 0 or overlap < 0:
        raise ValueError("segment must be positive and overlap non-negative")
    out: list[tuple[int, int]] = []
    start = 0
    while True:
        end = min(start + segment + overlap, size)
        out.append((start, end))
        if end >= size:
            return out
        start += segment


@dataclass(frozen=True)
class Clamd:
    host: str
    port: int
    timeout: float = 300.0  # waiting for a verdict: clamd may scan a large segment for minutes
    frame: int = FRAME

    async def _connect(self) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        try:
            return await asyncio.wait_for(
                asyncio.open_connection(self.host, self.port), timeout=_CONNECT_TIMEOUT_S
            )
        except (OSError, TimeoutError) as exc:
            raise ScannerError(f"cannot reach clamd at {self.host}:{self.port}: {exc}") from exc

    async def _reply(self, reader: asyncio.StreamReader, wait: float | None) -> str:
        try:
            data = await asyncio.wait_for(reader.readuntil(b"\0"), timeout=wait)
        except asyncio.IncompleteReadError as exc:
            data = exc.partial
        except (OSError, TimeoutError, asyncio.LimitOverrunError) as exc:
            raise ScannerError(f"no reply from clamd: {exc!r}") from exc
        if not data:
            raise ScannerError("clamd closed the connection without a reply")
        return data.decode("utf-8", "replace")

    async def command(self, name: str) -> str:
        """A one-line command such as ``PING`` or ``VERSION``."""
        reader, writer = await self._connect()
        try:
            writer.write(f"z{name}\0".encode())
            await writer.drain()
            return (await self._reply(reader, _CONNECT_TIMEOUT_S)).strip("\0\r\n ")
        finally:
            await _close(writer)

    async def version(self) -> str:
        return await self.command("VERSION")

    async def scan(self, chunks: AsyncIterable[bytes]) -> Reply:
        reader, writer = await self._connect()
        # Read while writing: clamd answers early (and hangs up) when a stream passes a limit. A reply that sits
        # unread when the connection is reset can be lost, so it is consumed as soon as it arrives.
        early = asyncio.create_task(self._reply(reader, None))
        try:
            try:
                writer.write(b"zINSTREAM\0")
                async for data in chunks:
                    if early.done():
                        break
                    view = memoryview(data)
                    for i in range(0, len(view), self.frame):
                        piece = view[i : i + self.frame]
                        writer.write(struct.pack("!I", len(piece)))
                        writer.write(piece)
                        await writer.drain()
                else:
                    writer.write(struct.pack("!I", 0))
                    await writer.drain()
            except OSError as exc:
                try:
                    raw = await asyncio.wait_for(asyncio.shield(early), _CONNECT_TIMEOUT_S)
                except (ScannerError, TimeoutError):
                    raise ScannerError(f"clamd closed the stream: {exc!r}") from exc
                return parse_reply(raw)
            try:
                return parse_reply(await asyncio.wait_for(asyncio.shield(early), self.timeout))
            except TimeoutError as exc:
                raise ScannerError(f"no reply from clamd within {self.timeout}s") from exc
        finally:
            early.cancel()
            with contextlib.suppress(asyncio.CancelledError, ScannerError):
                await early
            close = getattr(chunks, "aclose", None)
            if close is not None:  # stop the source (an S3 body) if we stopped early
                await close()
            await _close(writer)


async def _close(writer: asyncio.StreamWriter) -> None:
    writer.close()
    with contextlib.suppress(OSError):
        await writer.wait_closed()

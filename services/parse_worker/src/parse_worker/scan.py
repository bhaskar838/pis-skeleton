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
import socket
import struct
from collections.abc import AsyncIterable
from dataclasses import dataclass

MIB = 1024 * 1024
OVERLAP = MIB  # far longer than any byte signature
FRAME = MIB  # bytes per INSTREAM chunk
LIMITS_PREFIX = "Heuristics.Limits.Exceeded."
_CONNECT_TIMEOUT_S = 10.0
_MAX_REPLY = 64 * 1024  # clamd answers with one short line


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

    async def _connect(self) -> socket.socket:
        loop = asyncio.get_running_loop()
        try:
            async with asyncio.timeout(_CONNECT_TIMEOUT_S):
                family, kind, proto, _, address = (
                    await loop.getaddrinfo(self.host, self.port, type=socket.SOCK_STREAM)
                )[0]
                sock = socket.socket(family, kind, proto)
                sock.setblocking(False)
                try:
                    await loop.sock_connect(sock, address)
                except BaseException:
                    sock.close()
                    raise
                return sock
        except (OSError, TimeoutError) as exc:
            raise ScannerError(f"cannot reach clamd at {self.host}:{self.port}: {exc}") from exc

    async def _reply(self, sock: socket.socket, wait: float | None) -> str:
        loop = asyncio.get_running_loop()
        data = bytearray()
        try:
            async with asyncio.timeout(wait):
                while b"\0" not in data:
                    chunk = await loop.sock_recv(sock, 4096)
                    if not chunk:
                        break
                    data += chunk
                    if len(data) > _MAX_REPLY:
                        raise ScannerError(f"no reply from clamd: a line longer than {_MAX_REPLY} bytes")
        except (OSError, TimeoutError) as exc:
            if not data:  # a reply cut short by the reset is still a reply
                raise ScannerError(f"no reply from clamd: {exc!r}") from exc
        if not data:
            raise ScannerError("clamd closed the connection without a reply")
        return bytes(data).split(b"\0", 1)[0].decode("utf-8", "replace")

    async def command(self, name: str) -> str:
        """A one-line command such as ``PING`` or ``VERSION``."""
        sock = await self._connect()
        try:
            await asyncio.get_running_loop().sock_sendall(sock, f"z{name}\0".encode())
            return (await self._reply(sock, _CONNECT_TIMEOUT_S)).strip("\0\r\n ")
        finally:
            sock.close()

    async def version(self) -> str:
        return await self.command("VERSION")

    async def scan(self, chunks: AsyncIterable[bytes]) -> Reply:
        loop = asyncio.get_running_loop()
        sock = await self._connect()
        # Read while writing: clamd answers early (and hangs up) when a stream passes a limit. The reply is read from
        # the socket itself, not through an asyncio stream: a stream transport stops reading as soon as a write fails,
        # and on Linux the write fails exactly when clamd's reset arrives, so its reply would be dropped unread.
        early = asyncio.create_task(self._reply(sock, None))
        try:
            try:
                await loop.sock_sendall(sock, b"zINSTREAM\0")
                async for data in chunks:
                    if early.done():
                        break
                    view = memoryview(data)
                    for i in range(0, len(view), self.frame):
                        piece = view[i : i + self.frame]
                        await loop.sock_sendall(sock, struct.pack("!I", len(piece)))
                        await loop.sock_sendall(sock, piece)
                else:
                    await loop.sock_sendall(sock, struct.pack("!I", 0))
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
            sock.close()

"""One file being written over SFTP, streamed to its staging key.

SFTP writes carry an offset. Clients send them in order (OpenSSH, WinSCP, FileZilla, rclone), possibly several at a
time, so a few may arrive ahead of a gap: those are held (at most ``MAX_AHEAD`` bytes) until the gap is filled.
Rewriting bytes already received is refused: the file goes to staging as it arrives, and nothing is ever read back.

Small files become one object; a file that outgrows one part becomes an S3 multipart upload, one part at a time, so
memory stays at about one part per open file. Parts are sized so the largest allowed file fits in S3's 10 000 parts.
"""

from __future__ import annotations

from sftp_gateway.store import Staging

MIB = 1024 * 1024
MIN_PART = 8 * MIB
MAX_PARTS = 9_000  # S3 allows 10 000
MAX_AHEAD = 4 * MIB

TOO_LARGE = "upload-too-large"
OUT_OF_ORDER = "transfer-out-of-order"


class WriteRefusedError(Exception):
    """The write cannot be taken: ``code`` says why (``upload-too-large`` or ``transfer-out-of-order``)."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def part_size(max_bytes: int) -> int:
    """At least 8 MiB; larger when the limit would otherwise need more than ``MAX_PARTS`` parts (whole MiB)."""
    needed = -(-max_bytes // MAX_PARTS)
    return max(MIN_PART, -(-needed // MIB) * MIB)


class StagingWriter:
    def __init__(self, staging: Staging, key: str, max_bytes: int, *, part_bytes: int | None = None) -> None:
        self.staging = staging
        self.key = key
        self.max_bytes = max_bytes
        self.part_bytes = part_bytes or part_size(max_bytes)
        self.size = 0  # bytes received without a gap, from offset 0
        self.finished = False
        self._buffer = bytearray()
        self._ahead: dict[int, bytes] = {}
        self._ahead_bytes = 0
        self._upload_id: str | None = None
        self._etags: list[str] = []

    async def write(self, offset: int, data: bytes) -> None:
        if offset + len(data) > self.max_bytes:
            raise WriteRefusedError(TOO_LARGE)
        if offset < self.size:
            raise WriteRefusedError(OUT_OF_ORDER)
        if offset > self.size:
            if offset in self._ahead or self._ahead_bytes + len(data) > MAX_AHEAD:
                raise WriteRefusedError(OUT_OF_ORDER)
            self._ahead[offset] = bytes(data)
            self._ahead_bytes += len(data)
            return
        self._append(data)
        while self.size in self._ahead:
            chunk = self._ahead.pop(self.size)
            self._ahead_bytes -= len(chunk)
            self._append(chunk)
        while len(self._buffer) >= self.part_bytes:
            await self._flush(self.part_bytes)

    def _append(self, data: bytes) -> None:
        self._buffer += data
        self.size += len(data)

    async def _flush(self, n: int) -> None:
        if self._upload_id is None:
            self._upload_id = await self.staging.start(self.key)
        chunk = bytes(self._buffer[:n])
        del self._buffer[:n]
        self._etags.append(await self.staging.part(self.key, self._upload_id, len(self._etags) + 1, chunk))

    async def finish(self) -> int:
        """Store what was received; returns its size. A gap that was never filled refuses the file."""
        if self._ahead:
            raise WriteRefusedError(OUT_OF_ORDER)
        if self._upload_id is None:
            await self.staging.put(self.key, bytes(self._buffer))
        else:
            if self._buffer:
                await self._flush(len(self._buffer))
            await self.staging.complete(self.key, self._upload_id, self._etags)
        self._buffer = bytearray()
        self.finished = True
        return self.size

    async def abort(self) -> None:
        """Drop an unfinished file. Best effort: the bucket's lifecycle rule also removes unfinished multipart
        uploads, and the stale-upload sweeper removes anything left at the staging key."""
        self._buffer = bytearray()
        self._ahead.clear()
        self._ahead_bytes = 0
        if self._upload_id is not None and not self.finished:
            upload_id, self._upload_id = self._upload_id, None
            await self.staging.abort(self.key, upload_id)

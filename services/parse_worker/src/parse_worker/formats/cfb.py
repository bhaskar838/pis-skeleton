"""The sector chains of an OLE2 compound file (``.xls``), walked before calamine follows them (P1-T14).

A compound file keeps its streams in sectors linked by a table (the FAT; small streams in 64-byte mini sectors
linked by the mini FAT). calamine 0.38 (python-calamine 0.10, ``cfb.rs``) reads the directory's chain until it ends,
with no length limit, and every other chain until its declared length: a chain that loops back on itself grows a
buffer until memory runs out and the process aborts. The parse sandbox's memory limit contains that, but the file
deserves its real reason: a well-formed compound file never has a loop, so a loop in a chain calamine would follow
is ``CORRUPT_FILE`` here first. Chains are followed in calamine's order, as far as calamine would follow them; where
calamine would stop with an error of its own (a sector past the end of the file, a header it refuses), there is no
verdict and calamine reports it.
"""

from __future__ import annotations

import os
import struct
from collections.abc import Callable
from pathlib import Path
from typing import IO

MAGIC = bytes.fromhex("d0cf11e0a1b11ae1")
ENDOFCHAIN = 0xFFFFFFFE
RESERVED = 0xFFFFFFFA  # this and above: not a sector
DIFSECT = 0xFFFFFFFC
MINI_SECTOR = 64
MINI_STREAM_CUTOFF = 4096  # smaller streams live in the mini stream
DIRECTORY_ENTRY = 128
# The streams calamine reads from an .xls file: the workbook (BIFF8, or BIFF5's "Book") and its properties.
STREAMS = ("Workbook", "Book", "\x05SummaryInformation", "\x05DocumentSummaryInformation")
UNLIMITED = 1 << 62


class _NoVerdictError(Exception):
    """calamine would stop here with an error of its own."""


class _LoopError(Exception):
    """A chain calamine follows loops."""


def chain_loops(path: Path) -> bool | None:
    """Whether a chain calamine follows in this compound file loops; ``None`` when calamine would stop first."""
    with path.open("rb") as fh:
        try:
            return _Container(fh).loops()
        except (_NoVerdictError, struct.error):
            return None


def workbook_stream(path: Path) -> bytes | None:
    """The workbook stream as calamine reads it ("Workbook", else "Book"); ``None`` when there is none, a chain
    loops (``chain_loops`` says so) or calamine would stop with an error of its own."""
    with path.open("rb") as fh:
        try:
            return _Container(fh).workbook()
        except (_NoVerdictError, _LoopError, struct.error):
            return None


class _Container:
    def __init__(self, fh: IO[bytes]) -> None:
        self.fh = fh
        size = os.fstat(fh.fileno()).st_size
        header = fh.read(512)
        if len(header) < 512 or not header.startswith(MAGIC) or header[32:34] != b"\x06\x00":
            raise _NoVerdictError
        shift = struct.unpack_from("<H", header, 30)[0]
        if shift not in (9, 12):
            raise _NoVerdictError
        self.version = struct.unpack_from("<H", header, 26)[0]
        self.sector = 1 << shift
        self.maxid = size // self.sector  # as calamine bounds sector numbers
        self.dir_start, _, _, self.mini_fat_start, self.mini_fat_len, difat_start = struct.unpack_from(
            "<6I", header, 48
        )
        self.difat = list(struct.unpack_from("<109I", header, 76))
        self.fat = self._fat(difat_start)

    def loops(self) -> bool:
        try:
            entries = self._entries()
            mini_fat, _ = self._minis(entries[0])
        except _LoopError:
            return True
        # calamine reads "Book" when "Workbook" is missing or fails, and the properties apart
        for name in STREAMS:
            entry = _find(entries, name)
            if entry is not None and self._stream_loops(entry, mini_fat):
                return True
        return False

    def workbook(self) -> bytes | None:
        entries = self._entries()
        mini_fat, ministream = self._minis(entries[0])
        for name in STREAMS[:2]:
            entry = _find(entries, name)
            if entry is None:
                continue
            length = self._length(entry)
            try:
                if length < MINI_STREAM_CUTOFF:

                    def mini(sector: int) -> bytes:
                        if (sector + 1) * MINI_SECTOR > len(ministream):
                            raise _NoVerdictError  # calamine would read past the mini stream, from the file
                        return ministream[sector * MINI_SECTOR : (sector + 1) * MINI_SECTOR]

                    data, looped = self._chain(_start(entry), mini_fat, length, MINI_SECTOR, mini)
                else:
                    data, looped = self._chain(_start(entry), self.fat, length, fetch=self._read)
            except _NoVerdictError:
                continue
            if looped:
                raise _LoopError
            return data[:length]
        return None

    def _entries(self) -> list[bytes]:
        directory, looped = self._chain(self.dir_start, self.fat, UNLIMITED, fetch=self._read)
        if looped:
            raise _LoopError
        entries = [
            directory[at : at + DIRECTORY_ENTRY]
            for at in range(0, len(directory) - DIRECTORY_ENTRY + 1, DIRECTORY_ENTRY)
        ]
        if not entries or (self.version != 3 and _start(entries[0]) == ENDOFCHAIN):
            raise _NoVerdictError
        return entries

    def _minis(self, root: bytes) -> tuple[list[int], bytes]:
        """The mini FAT and the mini stream (the root entry's), when the file has a mini FAT."""
        if self.mini_fat_len == 0:
            return [], b""
        ministream, looped = self._chain(_start(root), self.fat, self._length(root), fetch=self._read)
        if looped:
            raise _LoopError
        size = self.mini_fat_len * self.sector
        table, looped = self._chain(self.mini_fat_start, self.fat, size, fetch=self._read)
        if looped:
            raise _LoopError
        return _u32s(table), ministream

    def _stream_loops(self, entry: bytes, mini_fat: list[int]) -> bool:
        length = self._length(entry)
        try:
            if length < MINI_STREAM_CUTOFF:
                return self._chain(_start(entry), mini_fat, length, MINI_SECTOR)[1]
            return self._chain(_start(entry), self.fat, length)[1]
        except _NoVerdictError:
            return False

    def _fat(self, difat_start: int) -> list[int]:
        sector, seen = difat_start, 0
        while sector < RESERVED:  # the DIFAT chain: calamine stops it after maxid + 1 sectors
            seen += 1
            if seen > self.maxid + 1:
                raise _NoVerdictError
            self.difat += _u32s(self._read(sector))
            if not self.difat:
                raise _NoVerdictError
            sector = self.difat.pop()
        fat: list[int] = []
        for sector in self.difat:
            if sector < DIFSECT:
                fat += _u32s(self._read(sector))
        return fat

    def _chain(
        self,
        sector: int,
        table: list[int],
        length: int,
        unit: int = 0,
        fetch: Callable[[int], bytes] | None = None,
    ) -> tuple[bytes, bool]:
        """Follow a chain as calamine does, until it ends or ``length`` bytes are in; whether it came back to a
        sector it had passed. With ``fetch``, the chain's bytes too."""
        unit = unit or self.sector
        maxid = self.maxid if unit == self.sector else self.maxid * 8
        data, got, seen = bytearray(), 0, set()
        while sector != ENDOFCHAIN:
            if sector in seen:
                return bytes(data), True
            if sector > maxid:  # calamine: past the end of the file
                raise _NoVerdictError
            seen.add(sector)
            got += unit
            if fetch is not None:
                data += fetch(sector)
            if got >= length:
                break
            if sector >= len(table):  # calamine panics
                raise _NoVerdictError
            sector = table[sector]
        return bytes(data), False

    def _read(self, sector: int) -> bytes:
        if sector > self.maxid:
            raise _NoVerdictError
        self.fh.seek((sector + 1) * self.sector)  # the header takes the first sector's room
        return self.fh.read(self.sector)

    def _length(self, entry: bytes) -> int:
        if self.sector == 512:
            return int(struct.unpack_from("<I", entry, 120)[0])
        return int(struct.unpack_from("<Q", entry, 120)[0])


def _u32s(data: bytes) -> list[int]:
    return list(struct.unpack(f"<{len(data) // 4}I", data[: len(data) // 4 * 4]))


def _start(entry: bytes) -> int:
    return int(struct.unpack_from("<I", entry, 116)[0])


def _find(entries: list[bytes], name: str) -> bytes | None:
    """The first entry of that name, as calamine finds it."""
    return next((e for e in entries if _name(e) == name.encode().lower()), None)


def _name(entry: bytes) -> bytes:
    """A directory entry's name as calamine compares it: UTF-8 up to the first NUL, ASCII letters lowered."""
    return entry[:64].decode("utf-16-le", "replace").split("\x00", 1)[0].encode().lower()

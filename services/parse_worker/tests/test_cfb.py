"""The compound-file chain walk calamine gets to skip (P1-T14): every chain calamine follows, as far as it would."""

from __future__ import annotations

import struct
from collections.abc import Callable
from pathlib import Path

import pytest

from parse_worker.formats.cfb import chain_loops
from parse_worker.testing import Sheet, make_xls

CORPUS = Path(__file__).parent / "corpus"
SECTOR = 512
SMALL = make_xls([Sheet("Members", [["Members"], ["id", "name"], [1, "Asha"]], merges=[(0, 0, 0, 1)])])
LEDGER = [["id", "name", "amount"], *([i, f"name {i}", i * 1.5] for i in range(400))]
MEDIUM = make_xls([Sheet("Ledger", LEDGER[:41])])  # a workbook stream in mini sectors, over several sectors
BIG = make_xls([Sheet("Ledger", LEDGER)])  # a workbook stream in sectors


class Compound:
    """A compound file written by ``make_xls``: one FAT sector (sector 0), the directory, the mini FAT."""

    def __init__(self, data: bytes) -> None:
        self.data = bytearray(data)
        assert struct.unpack_from("<H", self.data, 30)[0] == 9  # 512-byte sectors
        assert struct.unpack_from("<2I", self.data, 76) == (0, 0xFFFFFFFF)  # the FAT is sector 0 alone
        self.dir_start = struct.unpack_from("<I", self.data, 48)[0]
        self.mini_fat_start = struct.unpack_from("<I", self.data, 60)[0]

    def entry(self, name: str) -> tuple[int, int]:
        """A directory entry's start sector and length (the directory fits one sector here)."""
        at = (self.dir_start + 1) * SECTOR
        for entry in range(at, at + SECTOR, 128):
            if self.data[entry : entry + 64].decode("utf-16-le").split("\x00")[0] == name:
                start, length = struct.unpack_from("<2I", self.data, entry + 116)
                return int(start), int(length)
        raise AssertionError(name)

    def link(self, sector: int, to: int) -> None:
        struct.pack_into("<I", self.data, SECTOR + 4 * sector, to)

    def mini_link(self, sector: int, to: int) -> None:
        struct.pack_into("<I", self.data, (self.mini_fat_start + 1) * SECTOR + 4 * sector, to)

    def write(self, path: Path) -> Path:
        path.write_bytes(bytes(self.data))
        return path


@pytest.mark.parametrize(
    "data",
    [SMALL, MEDIUM, BIG, (CORPUS / "spreadsheet" / "legacy.xls").read_bytes()],
    ids=["small", "medium", "big", "legacy"],
)
def test_real_compound_files_have_no_loop(tmp_path: Path, data: bytes) -> None:
    path = tmp_path / "book.xls"
    path.write_bytes(data)
    assert chain_loops(path) is False


def test_a_loop_in_the_directory_chain(tmp_path: Path) -> None:
    book = Compound(SMALL)
    book.link(book.dir_start, book.dir_start)
    assert chain_loops(book.write(tmp_path / "x.xls")) is True


def test_a_loop_in_the_mini_stream_and_the_mini_fat(tmp_path: Path) -> None:
    book = Compound(MEDIUM)
    root, length = book.entry("Root Entry")
    assert length > SECTOR  # the mini stream spans sectors: its first one can lead back to itself
    book.link(root, root)
    assert chain_loops(book.write(tmp_path / "x.xls")) is True
    book = Compound(MEDIUM)
    # One sector of mini FAT: read once, its link never followed.
    book.link(book.mini_fat_start, book.mini_fat_start)
    assert chain_loops(book.write(tmp_path / "x.xls")) is False


def test_a_loop_in_the_workbook_stream_in_mini_sectors(tmp_path: Path) -> None:
    book = Compound(MEDIUM)
    start, length = book.entry("Workbook")
    assert 64 < length < 4096
    book.mini_link(start, start)
    assert chain_loops(book.write(tmp_path / "x.xls")) is True


def test_a_loop_in_the_workbook_stream_in_sectors(tmp_path: Path) -> None:
    book = Compound(BIG)
    start, length = book.entry("Workbook")
    assert length >= 4096
    book.link(start, start)
    assert chain_loops(book.write(tmp_path / "x.xls")) is True


def test_a_loop_past_the_declared_length_is_never_followed(tmp_path: Path) -> None:
    # calamine stops at the stream's length: the last sector's link is never read.
    book = Compound(BIG)
    start, length = book.entry("Workbook")
    last = start + (length + SECTOR - 1) // SECTOR - 1  # make_xls writes the stream's sectors in a row
    assert struct.unpack_from("<I", book.data, SECTOR + 4 * last)[0] == 0xFFFFFFFE
    book.link(last, start)
    assert chain_loops(book.write(tmp_path / "x.xls")) is False


@pytest.mark.parametrize(
    "damage",
    [
        lambda d: d[:300],  # no whole header
        lambda d: b"PK" + d[2:],  # not a compound file
        lambda d: d[:30] + b"\x0a\x00" + d[32:],  # a sector size calamine refuses
        lambda d: d[:48] + struct.pack("<I", 9_999) + d[52:],  # the directory past the end of the file
        lambda d: d[: SECTOR + 4] + struct.pack("<I", 70_000) + d[SECTOR + 8 :],  # a link past the end
    ],
    ids=["short", "not-cfb", "sector-size", "directory-past-end", "link-past-end"],
)
def test_no_verdict_where_calamine_stops_on_its_own(tmp_path: Path, damage: Callable[[bytes], bytes]) -> None:
    path = tmp_path / "x.xls"
    path.write_bytes(damage(SMALL))
    assert chain_loops(path) is None

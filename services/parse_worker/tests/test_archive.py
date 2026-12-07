"""Archive expansion (P1-T8a, ADR-0024): one level of zip, tar, compressed files, 7z and RAR under bomb limits.

RAR and encrypted 7z samples come from libarchive's test suite (``tests/corpus/archive``, see its NOTICE.md); 7z and
RAR need ``bsdtar`` (Windows 10+ ships it as ``tar.exe``), so those tests skip where it is missing.
"""

from __future__ import annotations

import bz2
import gzip
import io
import lzma
import os
import random
import stat
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path
from typing import Any

import pytest
from backports import zstd

from parse_worker.archives import (
    COMPANION,
    DBF,
    PENDING,
    QUARANTINED,
    WAITING,
    Budget,
    _Member,
    nothing_found,
    pair_companions,
    unwrapped_name,
)
from parse_worker.contracts import (
    ARCHIVE,
    ARCHIVE_LIMIT_EXCEEDED,
    CORRUPT_FILE,
    ENCRYPTED_FILE,
    NO_TABLES_FOUND,
    PARSER_DISABLED,
    UNSAFE_ARCHIVE_ENTRY,
    UNSUPPORTED_FORMAT,
)
from parse_worker.formats import ParseError, default_registry
from parse_worker.formats import archive as archive_mod
from parse_worker.formats.archive import (
    BYTES,
    ENTRIES,
    MAX_NAME,
    InvalidExpansionError,
    Limits,
    bsdtar,
    clean_name,
    expand,
    expansion_from_dict,
    gzip_name,
    looks_like_tar,
)
from parse_worker.formats.copybook import COPYBOOK
from parse_worker.pipeline import route_decision
from parse_worker.sniff import ENCRYPTED, FileSource, sniff

CORPUS = Path(__file__).parent / "corpus" / "archive"
PLENTY = Limits(entries=1000, bytes=1 << 30)
CSV = b"id,name\n1,Asha\n2,Ravi\n"
needs_bsdtar = pytest.mark.skipif(bsdtar() is None, reason="bsdtar (libarchive) is not installed")


def write(tmp_path: Path, name: str, data: bytes) -> Path:
    path = tmp_path / name
    path.write_bytes(data)
    return path


def run(tmp_path: Path, data: bytes, fmt: str, limits: Limits = PLENTY) -> tuple[Any, Path]:
    src = write(tmp_path, "input", data)
    out = tmp_path / "out"
    out.mkdir()
    return expand(src, fmt, out, limits), out


def contents(out: Path, expansion: Any) -> dict[str | None, bytes]:
    return {m.name: (out / m.file).read_bytes() for m in expansion.members if m.file}


def make_zip(entries: list[tuple[str, bytes]], *, method: int = zipfile.ZIP_DEFLATED) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", method) as zf:
        for name, data in entries:
            zf.writestr(name, data)
    return buf.getvalue()


def patch_headers(data: bytes, field: tuple[int, int], value: int) -> bytes:
    """Overwrite a 2-byte field in every local (offset field[0]) and central (field[1]) zip header."""
    out = bytearray(data)
    for sig, at in ((b"PK\x03\x04", field[0]), (b"PK\x01\x02", field[1])):
        pos = out.find(sig)
        while pos != -1:
            out[pos + at : pos + at + 2] = value.to_bytes(2, "little")
            pos = out.find(sig, pos + 4)
    return bytes(out)


def make_tar(add: Any) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tf:
        add(tf)
    return buf.getvalue()


def add_file(tf: tarfile.TarFile, name: str, data: bytes) -> None:
    info = tarfile.TarInfo(name)
    info.size = len(data)
    tf.addfile(info, io.BytesIO(data))


def add_kind(tf: tarfile.TarFile, name: str, kind: bytes, target: str = "") -> None:
    info = tarfile.TarInfo(name)
    info.type = kind
    info.linkname = target
    tf.addfile(info)


# ------------------------------------------------------------------------------------------------ names
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("data/sales.csv", "data/sales.csv"),
        ("/abs/b.txt", "abs/b.txt"),
        ("C:\\win\\c.txt", "win/c.txt"),
        ("./x/./y.csv", "x/y.csv"),
        ("a//b", "a/b"),
        ("../evil.sh", None),
        ("a/../../b", None),
        ("..\\..\\evil.bat", None),
        ("", None),
        ("/", None),
        ("./", None),
        ("tab\there", "tab\ufffdhere"),
        ("na\u00efve.txt", "na\u00efve.txt"),
    ],
)
def test_clean_name(raw: str, expected: str | None) -> None:
    assert clean_name(raw) == expected


def test_long_names_are_capped_for_the_locator() -> None:
    name = clean_name("d/" + "x" * 5000)
    assert name is not None and len(name) == MAX_NAME and name.endswith("\u2026")


def test_undecodable_tar_names_become_valid_text() -> None:
    raw = b"caf\xe9.csv".decode("utf-8", "surrogateescape")
    assert clean_name(raw) == "caf\ufffd.csv"


def test_gzip_name_reads_the_stored_file_name(tmp_path: Path) -> None:
    named = tmp_path / "named.gz"
    with named.open("wb") as raw, gzip.GzipFile("exports/sales.csv", "wb", fileobj=raw, mtime=0) as gz:
        gz.write(CSV)
    assert gzip_name(named) == "sales.csv"
    assert gzip_name(write(tmp_path, "bare.gz", gzip.compress(CSV, mtime=0))) is None
    assert gzip_name(write(tmp_path, "plain.txt", CSV)) is None


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("sales.csv.gz", "sales.csv"),
        ("REPORT.CSV.GZ", "REPORT.CSV"),
        ("data.tgz", "data.tar"),
        ("bundle.zip!/inner/books.xlsx.zst", "books.xlsx"),
        ("archive.tar.xz", "archive.tar"),
        ("noext", "noext"),
        (".gz", ".gz"),
        ("", "data"),
    ],
)
def test_unwrapped_name(name: str, expected: str) -> None:
    assert unwrapped_name(name) == expected


# -------------------------------------------------------------------------------------------------- zip
def test_zip_members_are_numbered_files_and_names_are_only_labels(tmp_path: Path) -> None:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("data/sales.csv", CSV)
        zf.writestr("../../evil.sh", b"rm -rf /")
        zf.writestr("/abs/b.txt", b"b")
        zf.writestr("folder/", b"")
        link = zipfile.ZipInfo("shortcut")
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        zf.writestr(link, "/etc/passwd")
    expansion, out = run(tmp_path, buf.getvalue(), "zip")
    assert [(m.name, m.file, m.refused) for m in expansion.members] == [
        ("data/sales.csv", "m000001", None),
        ("../../evil.sh", None, UNSAFE_ARCHIVE_ENTRY),
        ("abs/b.txt", "m000003", None),
    ]
    assert (expansion.entries, expansion.links, expansion.damaged) == (5, 1, False)
    assert sorted(p.name for p in out.iterdir()) == ["m000001", "m000003"]  # nothing else was written
    assert not any(p.name == "evil.sh" for p in tmp_path.rglob("*"))
    assert (out / "m000001").read_bytes() == CSV
    assert expansion.bytes == len(CSV) + 1


def test_password_protected_zip_is_encrypted(tmp_path: Path) -> None:
    data = make_zip([("a.csv", CSV)])
    encrypted = bytearray(data)
    for sig, at in ((b"PK\x03\x04", 6), (b"PK\x01\x02", 8)):
        encrypted[encrypted.find(sig) + at] |= 0x1
    with pytest.raises(ParseError) as err:
        run(tmp_path, bytes(encrypted), "zip")
    assert err.value.reason == ENCRYPTED_FILE


def test_a_damaged_zip_entry_is_refused_and_the_rest_extracted(tmp_path: Path) -> None:
    data = bytearray(
        make_zip([("first.csv", os.urandom(4096)), ("second.csv", CSV)], method=zipfile.ZIP_STORED)
    )
    start = data.find(b"first.csv") + len("first.csv")
    data[start + 100] ^= 0xFF  # inside the stored bytes: the CRC no longer matches
    expansion, out = run(tmp_path, bytes(data), "zip")
    assert [(m.name, m.refused) for m in expansion.members] == [
        ("first.csv", CORRUPT_FILE),
        ("second.csv", None),
    ]
    assert contents(out, expansion) == {"second.csv": CSV}


def test_a_compression_method_zipfile_lacks_is_unsupported(tmp_path: Path) -> None:
    data = patch_headers(make_zip([("a.csv", CSV)], method=zipfile.ZIP_STORED), (8, 10), 9)  # 9 = Deflate64
    expansion, _ = run(tmp_path, data, "zip")
    assert [(m.name, m.refused) for m in expansion.members] == [("a.csv", UNSUPPORTED_FORMAT)]


def test_an_unreadable_zip_is_corrupt(tmp_path: Path) -> None:
    with pytest.raises(ParseError) as err:
        run(tmp_path, b"PK\x03\x04" + os.urandom(200), "zip")
    assert err.value.reason == CORRUPT_FILE


def test_zip_entry_count_is_checked_from_the_directory(tmp_path: Path) -> None:
    data = make_zip([(f"f{i}.csv", CSV) for i in range(5)])
    with pytest.raises(ParseError) as err:
        run(tmp_path, data, "zip", Limits(entries=4, bytes=1 << 30))
    assert (err.value.reason, err.value.detail) == (ARCHIVE_LIMIT_EXCEEDED, ENTRIES)


def test_zip_bomb_stops_at_the_byte_limit_and_leaves_no_partial_file(tmp_path: Path) -> None:
    data = make_zip([("zeros.bin", bytes(8 * 1024 * 1024))])
    assert len(data) < 20_000  # 8 MiB of zeros deflates to almost nothing
    with pytest.raises(ParseError) as err:
        run(tmp_path, data, "zip", Limits(entries=10, bytes=1024 * 1024))
    assert (err.value.reason, err.value.detail) == (ARCHIVE_LIMIT_EXCEEDED, BYTES)
    assert list((tmp_path / "out").iterdir()) == []


def test_byte_limit_counts_across_members(tmp_path: Path) -> None:
    data = make_zip([(f"f{i}.bin", bytes(400_000)) for i in range(3)])
    with pytest.raises(ParseError) as err:
        run(tmp_path, data, "zip", Limits(entries=10, bytes=1_000_000))
    assert err.value.detail == BYTES


# -------------------------------------------------------------------------------------------------- tar
def test_tar_regular_files_only_links_and_devices_counted(tmp_path: Path) -> None:
    def add(tf: tarfile.TarFile) -> None:
        add_kind(tf, "dir", tarfile.DIRTYPE)
        add_file(tf, "dir/a.csv", CSV)
        add_kind(tf, "dir/link", tarfile.SYMTYPE, "/etc/passwd")
        add_kind(tf, "dir/hard", tarfile.LNKTYPE, "dir/a.csv")
        add_kind(tf, "dev", tarfile.CHRTYPE)
        add_file(tf, "../escape.csv", b"x")
        add_file(tf, "b.txt", b"hello")

    expansion, out = run(tmp_path, make_tar(add), "tar")
    assert [(m.name, m.refused) for m in expansion.members] == [
        ("dir/a.csv", None),
        ("../escape.csv", UNSAFE_ARCHIVE_ENTRY),
        ("b.txt", None),
    ]
    assert (expansion.entries, expansion.links) == (7, 3)
    assert contents(out, expansion) == {"dir/a.csv": CSV, "b.txt": b"hello"}


def test_tar_entry_limit_counts_headers_as_they_are_read(tmp_path: Path) -> None:
    def add(tf: tarfile.TarFile) -> None:
        for i in range(6):
            add_kind(tf, f"d{i}", tarfile.DIRTYPE)

    with pytest.raises(ParseError) as err:
        run(tmp_path, make_tar(add), "tar", Limits(entries=5, bytes=1 << 30))
    assert err.value.detail == ENTRIES


def test_an_empty_tar_has_no_members(tmp_path: Path) -> None:
    expansion, _ = run(tmp_path, make_tar(lambda tf: None), "tar")
    assert (expansion.members, expansion.entries, expansion.damaged) == ([], 0, False)


def test_garbage_tar_is_corrupt(tmp_path: Path) -> None:
    with pytest.raises(ParseError) as err:
        run(tmp_path, os.urandom(4096), "tar")
    assert err.value.reason == CORRUPT_FILE


COMPRESSORS = {
    "gzip": lambda b: gzip.compress(b, mtime=0),
    "bzip2": bz2.compress,
    "xz": lzma.compress,
    "zstd": zstd.compress,
}


@pytest.mark.parametrize("fmt", sorted(COMPRESSORS))
def test_compressed_tar_expands_in_one_step(tmp_path: Path, fmt: str) -> None:
    def add(tf: tarfile.TarFile) -> None:
        add_file(tf, "a.csv", CSV)
        add_file(tf, "sub/b.csv", CSV * 2)

    expansion, out = run(tmp_path, COMPRESSORS[fmt](make_tar(add)), fmt)
    assert contents(out, expansion) == {"a.csv": CSV, "sub/b.csv": CSV * 2}


@pytest.mark.parametrize("fmt", sorted(COMPRESSORS))
def test_a_compressed_file_is_one_unnamed_member(tmp_path: Path, fmt: str) -> None:
    expansion, out = run(tmp_path, COMPRESSORS[fmt](CSV), fmt)
    assert [(m.name, m.size) for m in expansion.members] == [(None, len(CSV))]
    assert expansion.entries == 1
    assert (out / "m000001").read_bytes() == CSV


def test_a_gzip_member_takes_the_stored_name(tmp_path: Path) -> None:
    buf = io.BytesIO()
    with gzip.GzipFile("sales.csv", "wb", fileobj=buf, mtime=0) as gz:
        gz.write(CSV)
    expansion, _ = run(tmp_path, buf.getvalue(), "gzip")
    assert [m.name for m in expansion.members] == ["sales.csv"]


def test_a_compressed_bomb_stops_at_the_byte_limit(tmp_path: Path) -> None:
    with pytest.raises(ParseError) as err:
        run(tmp_path, zstd.compress(bytes(4 * 1024 * 1024)), "zstd", Limits(entries=10, bytes=1024 * 1024))
    assert (err.value.reason, err.value.detail) == (ARCHIVE_LIMIT_EXCEEDED, BYTES)
    assert list((tmp_path / "out").iterdir()) == []


def test_an_empty_tgz_has_no_members_but_zeros_are_a_member(tmp_path: Path) -> None:
    empty = make_tar(lambda tf: None)
    assert len(empty) == 10240
    expansion, _ = run(tmp_path, gzip.compress(empty, mtime=0), "gzip")
    assert (expansion.members, expansion.damaged) == ([], False)
    (tmp_path / "out").rmdir()
    expansion, out = run(tmp_path, gzip.compress(bytes(20_000), mtime=0), "gzip")
    assert contents(out, expansion) == {None: bytes(20_000)}


def test_a_truncated_tgz_keeps_the_members_before_the_damage(tmp_path: Path) -> None:
    def add(tf: tarfile.TarFile) -> None:
        add_file(tf, "first.csv", CSV)
        add_file(tf, "second.bin", os.urandom(200_000))

    data = gzip.compress(make_tar(add), mtime=0)
    expansion, out = run(tmp_path, data[: len(data) // 2], "gzip")
    assert expansion.damaged
    assert contents(out, expansion) == {"first.csv": CSV}
    assert sorted(p.name for p in out.iterdir()) == ["m000001"]  # the broken member was removed


@pytest.mark.parametrize("fmt", ["gzip", "xz", "zstd", "bzip2"])
def test_damaged_compressed_data_is_corrupt(tmp_path: Path, fmt: str) -> None:
    head = COMPRESSORS[fmt](b"")[:6]  # a valid magic number, then noise
    with pytest.raises(ParseError) as err:
        run(tmp_path, head + os.urandom(300), fmt)
    assert err.value.reason == CORRUPT_FILE


def test_looks_like_tar() -> None:
    assert looks_like_tar(make_tar(lambda tf: add_file(tf, "a", b"x"))[:512])
    assert not looks_like_tar(bytes(512))  # zeros: an empty tar only if nothing follows (_expand_compressed)
    assert not looks_like_tar(CSV.ljust(512, b" "))
    assert not looks_like_tar(b"short")


def test_not_an_archive_format(tmp_path: Path) -> None:
    with pytest.raises(ParseError) as err:
        run(tmp_path, CSV, "csv")
    assert err.value.reason == UNSUPPORTED_FORMAT


# ------------------------------------------------------------------------------------------------ 7z, rar
@needs_bsdtar
def test_rar4_members_links_and_folders(tmp_path: Path) -> None:
    out = tmp_path / "out"
    out.mkdir()
    expansion = expand(CORPUS / "rar.rar", "rar", out, PLENTY)
    assert [(m.name, m.size) for m in expansion.members] == [("test.txt", 20), ("testdir/test.txt", 20)]
    assert (expansion.entries, expansion.links, expansion.damaged) == (5, 1, False)


@needs_bsdtar
def test_rar5_solid_archive(tmp_path: Path) -> None:
    out = tmp_path / "out"
    out.mkdir()
    expansion = expand(CORPUS / "rar5_multiple_files_solid.rar", "rar", out, PLENTY)
    assert [(m.name, m.size) for m in expansion.members] == [(f"test{i}.bin", 4096) for i in range(1, 5)]


@needs_bsdtar
def test_rar5_symlinks_are_counted_not_followed(tmp_path: Path) -> None:
    out = tmp_path / "out"
    out.mkdir()
    expansion = expand(CORPUS / "rar5_symlink.rar", "rar", out, PLENTY)
    assert [m.name for m in expansion.members] == ["file.txt"]
    assert expansion.links == 2


@needs_bsdtar
@pytest.mark.skipif(sys.platform == "win32", reason="Windows tar.exe cannot read this RAR5 sample")
def test_rar5_unicode_names(tmp_path: Path) -> None:
    out = tmp_path / "out"
    out.mkdir()
    expansion = expand(CORPUS / "rar5_unicode.rar", "rar", out, PLENTY)
    assert expansion.members and all(m.name and m.file for m in expansion.members)


@needs_bsdtar
def test_rar_entry_limit(tmp_path: Path) -> None:
    out = tmp_path / "out"
    out.mkdir()
    with pytest.raises(ParseError) as err:
        expand(CORPUS / "rar5_multiple_files_solid.rar", "rar", out, Limits(entries=2, bytes=1 << 30))
    assert err.value.detail == ENTRIES


@needs_bsdtar
def test_7z_written_by_bsdtar(tmp_path: Path) -> None:
    src = tmp_path / "src"
    (src / "sub").mkdir(parents=True)
    (src / "data.csv").write_bytes(CSV)
    (src / "sub" / "na\u00efve.txt").write_bytes(b"hello")
    archive = tmp_path / "x.7z"
    command = [str(bsdtar()), "-c", "--format", "7zip", "-f", str(archive), "-C", str(src), "data.csv", "sub"]
    subprocess.run(command, check=True)  # noqa: S603 - the test's own fixed arguments
    out = tmp_path / "out"
    out.mkdir()
    expansion = expand(archive, "7z", out, PLENTY)
    assert contents(out, expansion) == {"data.csv": CSV, "sub/na\u00efve.txt": b"hello"}


@needs_bsdtar
def test_a_rar_bomb_stops_at_the_byte_limit(tmp_path: Path) -> None:
    out = tmp_path / "out"
    out.mkdir()
    with pytest.raises(ParseError) as err:
        expand(CORPUS / "rar5_multiple_files_solid.rar", "rar", out, Limits(entries=100, bytes=6000))
    assert err.value.detail == BYTES


@needs_bsdtar
@pytest.mark.parametrize("seed", range(12))  # bsdtar reads some of these as an empty archive, exit status 0
def test_garbage_rar_is_corrupt(tmp_path: Path, seed: int) -> None:
    with pytest.raises(ParseError) as err:
        run(tmp_path, b"Rar!\x1a\x07\x01\x00" + random.Random(seed).randbytes(500), "rar")
    assert err.value.reason == CORRUPT_FILE


def test_without_bsdtar_7z_and_rar_are_unsupported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(archive_mod, "bsdtar", lambda: None)
    with pytest.raises(ParseError) as err:
        run(tmp_path, b"7z\xbc\xaf\x27\x1c" + bytes(26), "7z")
    assert (err.value.reason, err.value.detail) == (
        UNSUPPORTED_FORMAT,
        "no reader for 7z archives is installed",
    )


@pytest.mark.parametrize(
    "name",
    [
        "7zip_encryption.7z",
        "rar4_encrypted.rar",
        "rar4_encrypted_filenames.rar",
        "rar5_encrypted.rar",  # only its second file is encrypted
        "rar5_encrypted_filenames.rar",
        "rar_encryption_header.rar",
    ],
)
def test_encrypted_7z_and_rar_are_found_by_sniffing(name: str) -> None:
    sniffed = sniff(FileSource(CORPUS / name), name.rsplit(".", 1)[1])
    assert sniffed.format in ("7z", "rar")
    assert ENCRYPTED in sniffed.flags
    assert route_decision(sniffed, default_registry()).reason == ENCRYPTED_FILE


@pytest.mark.parametrize(
    "name", ["rar.rar", "rar5_multiple_files_solid.rar", "rar5_symlink.rar", "rar5_unicode.rar"]
)
def test_plain_rar_is_routed_to_the_archive_step(name: str) -> None:
    sniffed = sniff(FileSource(CORPUS / name), "rar")
    assert (sniffed.format, sniffed.flags) == ("rar", [])
    assert route_decision(sniffed, default_registry()).parser == ARCHIVE


def test_file_source_reads_ranges(tmp_path: Path) -> None:
    src = FileSource(write(tmp_path, "f", b"0123456789"))
    assert src.size == 10
    assert (src.read_at(2, 3), src.read_at(8, 10), src.read_at(10, 1), src.read_at(0, 0)) == (
        b"234",
        b"89",
        b"",
        b"",
    )


# ---------------------------------------------------------------------------------------- trust boundary
def test_an_expansion_survives_the_sandbox_boundary(tmp_path: Path) -> None:
    expansion, _ = run(tmp_path, make_zip([("a.csv", CSV), ("../b", b"x")]), "zip")
    assert expansion_from_dict(expansion.as_dict(), PLENTY) == expansion


def _doc(**changes: Any) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "members": [
            {"name": "a.csv", "file": "m000001", "size": 10, "refused": None},
            {"name": "../b", "file": None, "size": 0, "refused": UNSAFE_ARCHIVE_ENTRY},
        ],
        "entries": 3,
        "links": 0,
        "damaged": False,
    }
    doc.update(changes)
    return doc


def _member(**changes: Any) -> dict[str, Any]:
    return _doc(members=[{"name": "a.csv", "file": "m000001", "size": 10, "refused": None, **changes}])


@pytest.mark.parametrize(
    "doc",
    [
        [],
        _doc(members={}),
        _doc(damaged="no"),
        _doc(entries=-1),
        _doc(entries=True),
        _doc(links="1"),
        _member(extra=1),
        _member(file="../../etc/passwd"),
        _member(file="m1"),
        _member(file=None),
        _member(size=-1),
        _member(size=True),
        _member(name=""),
        _member(name="x" * (MAX_NAME + 1)),
        _member(refused="MALWARE_DETECTED", file=None, size=0),
        _member(refused=UNSAFE_ARCHIVE_ENTRY),  # a refusal with a file
        _member(refused=UNSAFE_ARCHIVE_ENTRY, file=None, size=0, name=None),
        _doc(members=[{"name": "a", "file": "m000001", "size": 1, "refused": None}] * 2),  # duplicate files
        _doc(entries=1),  # more members than entries
        _doc(entries=2000),  # over the entry limit
        _member(size=2 << 30),  # over the byte limit
    ],
)
def test_malformed_or_oversized_expansions_are_rejected(doc: Any) -> None:
    with pytest.raises(InvalidExpansionError):
        expansion_from_dict(doc, PLENTY)


# ------------------------------------------------------------------------------------------ worker rules
def test_budget_messages_name_the_panel_limit() -> None:
    budget = Budget(depth=5, entries=10_000, bytes=1, ratio=100, gigabytes=50, by_ratio=True)
    assert budget.message("depth") == "archives are nested more than 5 levels deep"
    assert budget.message(ENTRIES) == "the archive holds more than 10,000 entries"
    assert budget.message(BYTES) == "the archive expands to more than 100 times its size"
    assert (
        Budget(5, 10, 1, 100, 50, by_ratio=False).message(BYTES) == "the archive expands to more than 50 GB"
    )


def _member(
    n: int, path: str, outcome: str, *, parent: int | None = None, local: Path | None = None
) -> _Member:
    reason = UNSUPPORTED_FORMAT if outcome == WAITING else None
    parser = DBF if outcome == PENDING else None
    return _Member(n, path, parent, 1, 10, outcome=outcome, reason=reason, parser=parser, local=local)


def test_memo_and_index_files_pair_with_the_table_beside_them(tmp_path: Path) -> None:
    files = {name: tmp_path / name for name in ("memo", "index", "orphan", "elsewhere", "second", "nested")}
    for f in files.values():
        f.write_bytes(b"x")
    table = _member(1, "books/SALES.DBF", PENDING)
    other = _member(2, "STOCK.dbf", PENDING, parent=9)  # inside an inner archive
    members = [
        table,
        other,
        memo := _member(3, "books/sales.FPT", WAITING, local=files["memo"]),
        index := _member(4, "books/Sales.cdx", WAITING, local=files["index"]),
        orphan := _member(5, "books/PARTIES.FPT", WAITING, local=files["orphan"]),
        elsewhere := _member(6, "SALES.FPT", WAITING, local=files["elsewhere"]),  # another folder
        second := _member(7, "books/SALES.DBT", WAITING, local=files["second"]),  # the table has its memo
        nested := _member(8, "STOCK.FPT", WAITING, local=files["nested"]),  # top level, not the inner archive
    ]
    pair_companions(members)
    assert table.memo is memo and memo.local == files["memo"] and files["memo"].exists()
    assert (memo.outcome, memo.reason, memo.companion_of) == (COMPANION, None, 1)
    assert (index.outcome, index.companion_of, index.local) == (COMPANION, 1, None)
    assert (second.outcome, second.companion_of, second.local) == (COMPANION, 1, None)
    for m in (orphan, elsewhere, nested):
        assert (m.outcome, m.reason) == ("quarantined", UNSUPPORTED_FORMAT)
        assert m.companion_of is None and m.local is None
    assert other.memo is None
    assert not any(files[name].exists() for name in ("index", "orphan", "elsewhere", "second", "nested"))
    assert memo.report()["companion_of"] == 1
    # A companion is not a file that failed to give a table.
    assert nothing_found([memo.report(), index.report()]) == (NO_TABLES_FOUND, "the archive holds no files")


def test_a_copybook_pairs_with_every_data_file_of_its_name(tmp_path: Path) -> None:
    """``CUSTOMERS.CPY`` beside ``CUSTOMERS.DAT`` and ``customers.txt`` (P1-T7d, ADR-0033): both are read with it by
    the copybook parser. A data file with no copybook stays what it was; a copybook with no data file, a second
    copybook of a name already taken and a binary file nobody claimed are quarantined, their files removed."""
    files = {n: tmp_path / n for n in ("cpy", "dat", "txt", "lone", "spare", "notes", "blob", "again")}
    for f in files.values():
        f.write_bytes(b"x")

    def member(n: int, path: str, outcome: str, fmt: str, parser: str | None = None) -> _Member:
        reason = None if outcome == PENDING else UNSUPPORTED_FORMAT
        m = _Member(n, path, None, 1, 10, outcome=outcome, reason=reason, parser=parser, format=fmt)
        m.local = files[("cpy", "dat", "txt", "lone", "spare", "notes", "blob", "again")[n - 1]]
        return m

    members = [
        copybook := member(1, "extract/CUSTOMERS.CPY", WAITING, "copybook"),
        dat := member(2, "extract/CUSTOMERS.DAT", QUARANTINED, "binary"),  # kept on disk until pairing
        txt := member(3, "extract/customers.txt", PENDING, "text", "delimited"),
        lone := member(4, "extract/PARTIES.CPY", WAITING, "copybook"),
        spare := member(5, "extract/customers.cpy", WAITING, "copybook"),  # the name is taken
        notes := member(6, "extract/NOTES.TXT", PENDING, "text", "delimited"),
        blob := member(7, "extract/IMAGE.BIN", QUARANTINED, "binary"),
        again := member(8, "CUSTOMERS.DAT", QUARANTINED, "ebcdic-text"),  # another folder
    ]
    pair_companions(members)
    assert (copybook.outcome, copybook.reason, copybook.companion_of) == (COMPANION, None, 2)
    assert copybook.local == files["cpy"] and files["cpy"].exists()  # read with each data file
    for m in (dat, txt):
        assert (m.outcome, m.reason, m.parser, m.memo) == (PENDING, None, COPYBOOK, copybook)
        assert m.local is not None and m.local.exists()
    assert (notes.outcome, notes.parser, notes.memo) == (PENDING, "delimited", None)
    for m in (lone, spare, blob, again):
        assert (m.outcome, m.reason, m.local) == (QUARANTINED, UNSUPPORTED_FORMAT, None)
    assert not any(files[n].exists() for n in ("lone", "spare", "blob", "again"))


def test_a_switched_off_copybook_family_reads_neither_it_nor_its_data_files(tmp_path: Path) -> None:
    """ADR-0040: with ``copybook`` off, a copybook and the data files it would read are quarantined as
    PARSER_DISABLED (not left to the delimited parser) and their files removed; other members are untouched."""
    files = {n: tmp_path / n for n in ("cpy", "dat", "txt", "notes")}
    for f in files.values():
        f.write_bytes(b"x")
    copybook = _Member(
        1, "CUSTOMERS.CPY", None, 1, 10, outcome=WAITING, reason=UNSUPPORTED_FORMAT, format=COPYBOOK
    )
    dat = _Member(
        2, "CUSTOMERS.DAT", None, 1, 10, outcome=QUARANTINED, reason=UNSUPPORTED_FORMAT, format="binary"
    )
    txt = _Member(3, "customers.txt", None, 1, 10, outcome=PENDING, parser="delimited", format="text")
    notes = _Member(4, "NOTES.TXT", None, 1, 10, outcome=PENDING, parser="delimited", format="text")
    for m, name in ((copybook, "cpy"), (dat, "dat"), (txt, "txt"), (notes, "notes")):
        m.local = files[name]
    pair_companions([copybook, dat, txt, notes], frozenset({COPYBOOK}))
    for m in (copybook, dat, txt):
        assert (m.outcome, m.reason, m.parser, m.local, m.memo) == (
            QUARANTINED,
            PARSER_DISABLED,
            None,
            None,
            None,
        )
    assert not any(files[n].exists() for n in ("cpy", "dat", "txt"))
    assert (notes.outcome, notes.parser, notes.local) == (PENDING, "delimited", files["notes"])
    assert files["notes"].exists()

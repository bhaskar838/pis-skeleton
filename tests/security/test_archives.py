"""Hostile archives (P1-T14): no member is written outside its level directory, links are never followed, and every
bomb stops at a limit, whatever the entries' names and declared sizes say.

``formats.archive.expand`` runs in the parse sandbox; these tests run it directly and then look at the file system
around the output directory. Bombs that need the whole tree (nesting, the ratio cap, many levels) go through the
corpus harness, which expands level by level under the panel's default budget as ``ArchiveActivities`` does.
``services/parse_worker/tests/test_archive.py`` has the per-format cases; this file is the attack list.
"""

from __future__ import annotations

import importlib.util
import io
import re
import stat
import struct
import sys
import tarfile
import zipfile
from collections.abc import Iterator, Sequence
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from control_api.config.catalog import SETTINGS_BY_KEY
from parse_worker.contracts import ARCHIVE_LIMIT_EXCEEDED, CORRUPT_FILE, UNSAFE_ARCHIVE_ENTRY
from parse_worker.formats.archive import Expansion, Limits, expand
from parse_worker.formats.base import ParseError

ROOT = Path(__file__).resolve().parents[2]
MIB = 1024 * 1024
MEMBER_FILE = re.compile(r"^m\d{6}$")
PLENTY = Limits(entries=1000, bytes=64 * MIB)
DEPTH = int(SETTINGS_BY_KEY["wheels.archive_max_depth"].default)


def _harness() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "corpus_harness_archives", ROOT / "tests" / "corpus" / "harness.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


harness = _harness()


# ------------------------------------------------------------------------------------------------ builders
def zip_bytes(
    entries: Sequence[tuple[str | zipfile.ZipInfo, bytes]], method: int = zipfile.ZIP_DEFLATED
) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", method) as zf:
        for name, data in entries:
            zf.writestr(verbatim(name, method) if isinstance(name, str) else name, data)
    return buf.getvalue()


def verbatim(name: str, method: int) -> zipfile.ZipInfo:
    """An entry named exactly ``name``: on Windows ``ZipInfo`` turns ``\\`` into ``/``, which would make a Windows
    archiver's separator a copy of another case."""
    info = zipfile.ZipInfo(name, date_time=(2024, 1, 1, 0, 0, 0))
    info.filename = name
    info.compress_type = method
    info.external_attr = 0o600 << 16  # as writestr gives a file
    return info


def zip_link(name: str, target: str) -> tuple[zipfile.ZipInfo, bytes]:
    info = zipfile.ZipInfo(name)
    info.create_system = 3
    info.external_attr = (stat.S_IFLNK | 0o777) << 16
    return info, target.encode()


def zeros_zip(name: str, size: int) -> bytes:
    """One member of ``size`` zero bytes, written in pieces (a bomb is built without holding it in memory)."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf, zf.open(name, "w", force_zip64=True) as fh:
        block = bytes(MIB)
        for _ in range(size // MIB):
            fh.write(block)
    return buf.getvalue()


def tar_bytes(members: Sequence[tarfile.TarInfo | tuple[str, bytes]], mode: str = "w") -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode=mode, format=tarfile.PAX_FORMAT) as tf:
        for m in members:
            if isinstance(m, tarfile.TarInfo):
                tf.addfile(m)
            else:
                info = tarfile.TarInfo(m[0])
                info.size = len(m[1])
                tf.addfile(info, io.BytesIO(m[1]))
    return buf.getvalue()


def tar_special(name: str, kind: bytes, target: str = "") -> tarfile.TarInfo:
    info = tarfile.TarInfo(name)
    info.type, info.linkname = kind, target
    if kind == tarfile.CHRTYPE:
        info.devmajor, info.devminor = 1, 5
    return info


# ----------------------------------------------------------------------------------------------- the jail
def tree(root: Path) -> set[str]:
    return {p.relative_to(root).as_posix() for p in root.rglob("*")}


def jailed(tmp_path: Path, data: bytes, fmt: str, limits: Limits = PLENTY) -> tuple[Expansion, Path]:
    """Expand ``data`` into ``tmp_path/jail/out`` and check that nothing but numbered member files appeared."""
    (tmp_path / "outside.txt").write_bytes(b"secret")
    jail = tmp_path / "jail"
    out = jail / "out"
    out.mkdir(parents=True)
    archive = jail / f"archive.{fmt}"
    archive.write_bytes(data)
    before = tree(tmp_path)
    try:
        expansion = expand(archive, fmt, out, limits)
    finally:
        new = tree(tmp_path) - before
        assert all(p.startswith("jail/out/") for p in new), new  # nothing written beside or above the output
        for path in out.iterdir():
            assert MEMBER_FILE.match(path.name) and path.is_file() and not path.is_symlink(), path.name
        assert (tmp_path / "outside.txt").read_bytes() == b"secret"
    for member in expansion.members:
        if member.file:
            assert (out / member.file).read_bytes() != b"secret"  # no link was followed to the file beside it
    return expansion, out


def outcome(expansion: Expansion) -> list[tuple[str | None, str | None]]:
    return [(m.name, m.refused or "written") for m in expansion.members]


# ----------------------------------------------------------------------------------------------- traversal
def hostile_names(tmp_path: Path) -> Iterator[tuple[str, str | None]]:
    """Each name an archiver may store, and what it becomes: a label (written as m000001) or a refusal."""
    yield "../escape.csv", None
    yield "a/../../escape.csv", None
    yield "..\\escape.csv", None  # a Windows archiver's separator
    yield "a\\..\\..\\escape.csv", None
    yield "./../escape.csv", None
    yield (tmp_path / "absolute.csv").as_posix(), "absolute.csv"  # a real path beside the jail
    yield "/etc/cron.d/escape", "etc/cron.d/escape"
    yield "C:\\Windows\\escape.csv", "Windows/escape.csv"
    yield "C:escape.csv", "escape.csv"
    yield "\\\\server\\share\\escape.csv", "server/share/escape.csv"
    yield "a/./b//c.csv", "a/b/c.csv"


@pytest.mark.parametrize("fmt", ["zip", "tar", "gzip"])
def test_traversal_absolute_and_drive_names_never_leave_the_output(tmp_path: Path, fmt: str) -> None:
    cases = list(hostile_names(tmp_path))
    entries = [(name, f"row {i}\n".encode()) for i, (name, _) in enumerate(cases)]
    data = zip_bytes(entries) if fmt == "zip" else tar_bytes(entries, "w" if fmt == "tar" else "w:gz")
    expansion, out = jailed(tmp_path, data, fmt)
    assert not (tmp_path / "absolute.csv").exists() and not (tmp_path / "escape.csv").exists()
    assert len(expansion.members) == len(cases)
    for (raw, label), member in zip(cases, expansion.members, strict=True):
        if label is None:
            assert (member.refused, member.file) == (UNSAFE_ARCHIVE_ENTRY, None), raw
        else:
            assert member.refused is None and member.file is not None, raw
            assert member.name is not None and member.name.endswith(label.split("/")[-1]), raw
            assert ".." not in member.name.split("/") and not member.name.startswith("/"), raw
    written = sorted(p.name for p in out.iterdir())
    assert written == sorted(m.file for m in expansion.members if m.file)


def test_a_refused_entrys_bytes_are_never_written(tmp_path: Path) -> None:
    expansion, out = jailed(
        tmp_path, zip_bytes([("../../evil.sh", b"rm -rf /"), ("ok.csv", b"a\n1\n")]), "zip"
    )
    assert outcome(expansion) == [("../../evil.sh", UNSAFE_ARCHIVE_ENTRY), ("ok.csv", "written")]
    assert [p.read_bytes() for p in out.iterdir()] == [b"a\n1\n"]


# --------------------------------------------------------------------------------------------------- links
def test_zip_symlinks_are_counted_never_written_or_followed(tmp_path: Path) -> None:
    data = zip_bytes(
        [zip_link("link", "../../outside.txt"), zip_link("abs", "/etc/passwd"), ("ok.csv", b"a\n1\n")]
    )
    expansion, _ = jailed(tmp_path, data, "zip")
    assert (expansion.links, outcome(expansion)) == (2, [("ok.csv", "written")])


@pytest.mark.parametrize("mode", ["w", "w:gz", "w:xz"])
def test_tar_links_devices_and_a_write_through_a_symlink(tmp_path: Path, mode: str) -> None:
    """The classic tar attack: a symlink to a directory outside, then a file "inside" it. Members are numbered
    files, so the second entry is just a file; the link itself is never created."""
    members: list[tarfile.TarInfo | tuple[str, bytes]] = [
        tar_special("up", tarfile.SYMTYPE, str(tmp_path)),
        ("up/escape.csv", b"a\n1\n"),
        tar_special("hard", tarfile.LNKTYPE, "../outside.txt"),
        tar_special("abs-hard", tarfile.LNKTYPE, "/etc/passwd"),
        tar_special("zero", tarfile.CHRTYPE),
        tar_special("pipe", tarfile.FIFOTYPE),
    ]
    fmt = {"w": "tar", "w:gz": "gzip", "w:xz": "xz"}[mode]
    expansion, out = jailed(tmp_path, tar_bytes(members, mode), fmt)
    assert (expansion.links, outcome(expansion)) == (5, [("up/escape.csv", "written")])
    assert not (tmp_path / "escape.csv").exists()
    assert [p.read_bytes() for p in out.iterdir()] == [b"a\n1\n"]


# --------------------------------------------------------------------------------------------------- bombs
def quarantined(seen: dict[str, Any], reason: str, words: str) -> None:
    assert (seen["outcome"], seen["reason"]) == ("quarantined", reason), seen.get("detail")
    assert words in seen["detail"], seen["detail"]


def observe(tmp_path: Path, data: bytes, name: str) -> dict[str, Any]:
    path = tmp_path / name
    path.write_bytes(data)
    seen: dict[str, Any] = harness.observe(path)
    return seen


def test_a_high_ratio_member_stops_at_the_ratio_cap(tmp_path: Path) -> None:
    """80 MiB of zeros in a zip of about 80 KB: 100 × the upload is under the 64 MiB free allowance, so the cap is
    64 MiB, crossed while decompressing (the declared size is never trusted)."""
    data = zeros_zip("zeros.bin", 80 * MIB)
    assert len(data) < MIB
    quarantined(observe(tmp_path, data, "bomb.zip"), ARCHIVE_LIMIT_EXCEEDED, "100")


def test_a_bytes_bomb_leaves_no_partial_member(tmp_path: Path) -> None:
    with pytest.raises(ParseError) as caught:
        jailed(tmp_path, zeros_zip("zeros.bin", 16 * MIB), "zip", Limits(1000, 4 * MIB))
    assert (caught.value.reason, caught.value.detail) == (ARCHIVE_LIMIT_EXCEEDED, "bytes")
    assert list((tmp_path / "jail" / "out").iterdir()) == []


def test_a_gzip_bomb_stops_at_the_byte_limit(tmp_path: Path) -> None:
    import gzip

    data = gzip.compress(bytes(16 * MIB), mtime=0)
    with pytest.raises(ParseError) as caught:
        jailed(tmp_path, data, "gzip", Limits(1000, 4 * MIB))
    assert (caught.value.reason, caught.value.detail) == (ARCHIVE_LIMIT_EXCEEDED, "bytes")


def test_too_many_entries_stop_before_any_is_read(tmp_path: Path) -> None:
    entries = int(SETTINGS_BY_KEY["wheels.archive_max_entries"].default)
    data = zip_bytes([(f"f{i:05d}.csv", b"") for i in range(entries + 1)], zipfile.ZIP_STORED)
    quarantined(observe(tmp_path, data, "many.zip"), ARCHIVE_LIMIT_EXCEEDED, f"{entries:,} entries")


def test_too_many_tar_entries_stop_as_they_stream(tmp_path: Path) -> None:
    data = tar_bytes([(f"f{i}.csv", b"") for i in range(60)])
    with pytest.raises(ParseError) as caught:
        jailed(tmp_path, data, "tar", Limits(50, MIB))
    assert (caught.value.reason, caught.value.detail) == (ARCHIVE_LIMIT_EXCEEDED, "entries")


def nested(levels: int) -> bytes:
    data = zip_bytes([("data.csv", b"id,name\n1,Asha\n")])
    for level in range(levels - 1):
        data = zip_bytes([(f"level{levels - 1 - level}.zip", data)])
    return data


def test_archives_nested_to_the_depth_limit_open_and_deeper_ones_stop(tmp_path: Path) -> None:
    deepest = observe(tmp_path, nested(DEPTH), "deep.zip")
    assert deepest["outcome"] == "archive" and deepest["archive"]["depth"] == DEPTH
    quarantined(observe(tmp_path, nested(DEPTH + 1), "deeper.zip"), ARCHIVE_LIMIT_EXCEEDED, f"{DEPTH} levels")


def test_a_recursive_bomb_stops_at_the_ratio_cap(tmp_path: Path) -> None:
    """42.zip in small: 16 copies of 16 copies of 16 copies of 1 MiB of zeros (4 GiB) in a few tens of KB. The
    budget counts every level's bytes, so the expansion stops long before the leaves are all written."""
    data = zeros_zip("leaf.bin", MIB)
    for _ in range(3):
        data = zip_bytes([(f"copy{i:02d}.zip", data) for i in range(16)])
    assert len(data) < 256 * 1024
    quarantined(observe(tmp_path, data, "42.zip"), ARCHIVE_LIMIT_EXCEEDED, "100")


def test_a_member_lying_about_its_size_is_refused_not_trusted(tmp_path: Path) -> None:
    """The headers claim 100 bytes for 1 MiB: zipfile stops at the declared size, the CRC then fails, and the member
    is refused with nothing written."""
    data = bytearray(zeros_zip("liar.bin", MIB))
    struct.pack_into("<I", data, 22, 100)  # local header: uncompressed size
    central = data.find(b"PK\x01\x02")
    struct.pack_into("<I", data, central + 24, 100)  # central directory: uncompressed size
    expansion, out = jailed(tmp_path, bytes(data), "zip")
    assert outcome(expansion) == [("liar.bin", CORRUPT_FILE)] and list(out.iterdir()) == []


def overlapping(copies: int) -> bytes:
    """A non-recursive bomb (Fifield's overlapping entries): many directory records point at one compressed member."""
    data = zeros_zip("a.bin", MIB)
    central = data.find(b"PK\x01\x02")
    end = data.find(b"PK\x05\x06")
    record = data[central:end]
    directory = record * copies
    eocd = bytearray(data[end:])
    struct.pack_into("<HHII", eocd, 8, copies, copies, len(directory), central)
    return data[:central] + directory + bytes(eocd)


@pytest.mark.filterwarnings("ignore:Overlapped entries:UserWarning")  # zipfile 3.12's own, expected here
def test_overlapping_entries_cannot_multiply_the_output(tmp_path: Path) -> None:
    """Newer zipfile releases refuse a record whose member overlaps another's; 3.12 only warns ("possible zip
    bomb"), and the byte budget stops the expansion at 8 MiB. Either way nothing escapes and the output stays small."""
    limits = Limits(1000, 8 * MIB)
    result: Expansion | ParseError
    try:
        result, _ = jailed(tmp_path, overlapping(100), "zip", limits)
    except ParseError as exc:
        result = exc
    if isinstance(result, ParseError):
        assert (result.reason, result.detail) == (ARCHIVE_LIMIT_EXCEEDED, "bytes")
    else:
        assert result.bytes <= limits.bytes
        assert {m.refused for m in result.members[1:]} == {CORRUPT_FILE}
    out = tmp_path / "jail" / "out"
    assert sum(p.stat().st_size for p in out.iterdir()) <= limits.bytes

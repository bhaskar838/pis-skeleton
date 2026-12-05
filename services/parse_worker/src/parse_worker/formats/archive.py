"""Archive expansion (P1-T8a, ADR-0024): one level of an archive becomes its members, under bomb limits.

Runs in the parse sandbox (op ``expand``, plan D2): decompressors meet hostile input there, as parsers do. The
worker drives the recursion, so each member is scanned before anything opens it, and inner archives come back
here one level at a time.

* **zip** with :mod:`zipfile`: entries in directory order; a damaged entry is refused, the rest still extracted.
* **tar**, and tar compressed with gzip, bzip2, xz or zstd, in one streaming pass (:mod:`tarfile`).
* **gz, bz2, xz, zst** holding one file: that file is the only member, named by the gzip header when it has one.
* **7z, rar** with libarchive: ``bsdtar`` rewrites the entries as a pax tar stream, read like any tar.
* **E-mail files** (eml, msg, mbox, pst: ``formats.email``, ADR-0032): their attachments, or a PST's folders, are the
  members.

Rules for every format:

* **Names are labels, never paths.** Members are written as ``m000001``, ``m000002``, … in the output directory, so
  an entry cannot write outside it whatever its name says. Names are cleaned for the locator (``\\`` → ``/``,
  leading ``/``, ``./`` and drive letters dropped); a name with a ``..`` component is refused
  (``UNSAFE_ARCHIVE_ENTRY``) and its bytes are never written.
* **Links and special files** (symbolic and hard links, devices, FIFOs) are never followed; they are counted.
* **Bombs.** Every entry header counts against ``limits.entries`` and every decompressed byte against
  ``limits.bytes``, as they are read: declared sizes are never trusted. Crossing either stops the job with
  ``ARCHIVE_LIMIT_EXCEEDED`` (detail ``entries`` or ``bytes``; the worker names the panel limit).
* **Damage.** A stream that breaks off keeps the members completed before it (``damaged``); an archive with nothing
  readable is ``CORRUPT_FILE``. Password-protected entries make the whole archive ``ENCRYPTED_FILE``, as sniffing
  already does for zips; sniffing finds encrypted 7z and RAR too, because libarchive reports them only as "(null)".

Errors carry exception type names and counts, never names or bytes from the archive.
"""

from __future__ import annotations

import bz2
import gzip
import io
import lzma
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import zipfile
import zlib
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import IO, TYPE_CHECKING, Any, Protocol

from backports import zstd

from parse_worker.contracts import (
    ARCHIVE_LIMIT_EXCEEDED,
    CORRUPT_FILE,
    ENCRYPTED_FILE,
    UNSAFE_ARCHIVE_ENTRY,
    UNSUPPORTED_FORMAT,
)
from parse_worker.formats.base import ParseError

if TYPE_CHECKING:
    from _typeshed import WriteableBuffer

ARCHIVE_VERSION = "1"
COMPRESSED = frozenset({"gzip", "bzip2", "xz", "zstd"})
VIA_LIBARCHIVE = frozenset({"7z", "rar"})
ARCHIVE_FORMATS = frozenset({"zip", "tar"}) | COMPRESSED | VIA_LIBARCHIVE
MAIL_FORMATS = frozenset({"eml", "msg", "mbox", "pst"})  # e-mail files: containers of attachments (ADR-0032)
CONTAINER_FORMATS = ARCHIVE_FORMATS | MAIL_FORMATS  # what the archive step expands
NAMES = {
    "zip": "zip",
    "tar": "tar",
    "gzip": "gzip",
    "bzip2": "bzip2",
    "xz": "xz",
    "zstd": "zstd",
    "7z": "7z",
    "rar": "RAR",
}
# Which budget ran out (detail of ARCHIVE_LIMIT_EXCEEDED); LISTING: the member list outgrew one protocol frame.
ENTRIES, BYTES, LISTING = "entries", "bytes", "listing"
REFUSALS = frozenset({UNSAFE_ARCHIVE_ENTRY, UNSUPPORTED_FORMAT, CORRUPT_FILE})
CHUNK = 1024 * 1024
MAX_NAME = 1000  # locator values stay under the manifest's 1,024 characters
MEMBER_FILE = re.compile(r"^m\d{6,}$")
STDERR_LIMIT = 64 * 1024
TAIL_LIMIT = 64 * 1024  # bsdtar pads its tar output to 10 KiB records after the end-of-archive blocks
TAR_BLOCK = 512
TAR_RECORD = 20 * TAR_BLOCK  # an empty tar is one record of zeros (two end-of-archive blocks, padded)

# Raised by decompressors and archive readers on damaged input (gzip.BadGzipFile is an OSError; BadZipFile is not).
READ_ERRORS: tuple[type[BaseException], ...] = (
    zipfile.BadZipFile,
    tarfile.TarError,
    OSError,
    EOFError,
    ValueError,
    zlib.error,
    lzma.LZMAError,
    zstd.ZstdError,
)

OPEN_ERRORS: tuple[type[BaseException], ...] = (*READ_ERRORS, NotImplementedError)


class _Readable(Protocol):
    def read(self, size: int = ..., /) -> bytes: ...


class OutputError(Exception):
    """Writing a member failed (disk full): the job fails, the archive is not blamed."""


@dataclass(frozen=True)
class Limits:
    """What one expansion may still use of the upload's budget (the worker keeps the totals)."""

    entries: int
    bytes: int


@dataclass(frozen=True)
class Member:
    """An entry with content. ``file`` is its name in the output directory; ``refused`` says why it has none.
    ``name`` is ``None`` when the archive does not name it (a bare ``.gz`` without a stored name)."""

    name: str | None
    file: str | None = None
    size: int = 0
    refused: str | None = None


@dataclass
class Expansion:
    members: list[Member] = field(default_factory=list)
    entries: int = 0
    links: int = 0
    damaged: bool = False

    @property
    def bytes(self) -> int:
        return sum(m.size for m in self.members if m.file)

    def as_dict(self) -> dict[str, Any]:
        return {
            "members": [asdict(m) for m in self.members],
            "entries": self.entries,
            "links": self.links,
            "damaged": self.damaged,
        }


# -------------------------------------------------------------------------------------------------- names
_DRIVE = re.compile(r"^[A-Za-z]:")


def _text(raw: str) -> str:
    """Valid text for any name: tar keeps undecodable bytes as surrogates, control characters become U+FFFD."""
    try:
        text = raw.encode("utf-8", "surrogateescape").decode("utf-8", "replace")
    except UnicodeEncodeError:
        text = raw.encode("utf-8", "replace").decode("utf-8")
    return "".join("\ufffd" if ord(c) < 32 or ord(c) == 127 else c for c in text)


def _cap(text: str) -> str:
    return text if len(text) <= MAX_NAME else text[: MAX_NAME - 1] + "…"


def clean_name(raw: str) -> str | None:
    """The member's path for its locator, or ``None`` when it climbs out of the archive (or names nothing)."""
    text = _DRIVE.sub("", _text(raw).replace("\\", "/"))
    parts = [p for p in text.split("/") if p not in ("", ".")]
    if not parts or ".." in parts:
        return None
    return _cap("/".join(parts))


def shown_name(raw: str) -> str:
    """A refused entry's name as it was written, made printable (it is never used for anything else)."""
    return _cap(_text(raw)) or "?"


def gzip_name(path: Path) -> str | None:
    """The file name a gzip header stores (``gzip`` keeps it unless run with ``-n``), last component only."""
    with path.open("rb") as fh:
        head = fh.read(10 + 2 + 65535 + 4096)
    if len(head) < 10 or head[:2] != b"\x1f\x8b":
        return None
    flags, pos = head[3], 10
    if flags & 0x04:  # FEXTRA
        pos += 2 + int.from_bytes(head[pos : pos + 2], "little")
    if not flags & 0x08:  # FNAME
        return None
    end = head.find(b"\0", pos)
    if end < 0:
        return None
    return clean_name(head[pos:end].decode("latin-1").replace("\\", "/").rsplit("/", 1)[-1])


# ------------------------------------------------------------------------------------------------- writer
class _Writer:
    """Counts entries and bytes against the limits and writes members under numbered names."""

    def __init__(self, out: Path, limits: Limits) -> None:
        self.out = out
        self.limits = limits
        self.result = Expansion()
        self.written = 0

    def entry(self) -> None:
        self.result.entries += 1
        if self.result.entries > self.limits.entries:
            raise ParseError(ARCHIVE_LIMIT_EXCEEDED, ENTRIES)

    def link(self) -> None:
        self.result.links += 1

    def refuse(self, name: str, reason: str) -> None:
        self.result.members.append(Member(name, refused=reason))

    def extract(self, name: str | None, stream: _Readable) -> None:
        """Copy ``stream`` into the next member file. Read errors propagate (the caller knows what they mean);
        a partly written member is removed."""
        path = self.out / f"m{len(self.result.members) + 1:06d}"
        size = 0
        try:
            fh = path.open("wb")
        except OSError as exc:
            raise OutputError(type(exc).__name__) from None
        try:
            with fh:
                while block := stream.read(CHUNK):
                    size += len(block)
                    self.written += len(block)
                    if self.written > self.limits.bytes:
                        raise ParseError(ARCHIVE_LIMIT_EXCEEDED, BYTES)
                    try:
                        fh.write(block)
                    except OSError as exc:
                        raise OutputError(type(exc).__name__) from None
        except BaseException:
            path.unlink(missing_ok=True)
            raise
        self.result.members.append(Member(name, path.name, size))


# ---------------------------------------------------------------------------------------------------- zip
def _zip_kind(info: zipfile.ZipInfo) -> str:
    if info.is_dir():
        return "dir"
    kind = stat.S_IFMT(info.external_attr >> 16)  # Unix mode, when the archiver recorded one
    if kind in (0, stat.S_IFREG):
        return "file"
    return "dir" if kind == stat.S_IFDIR else "link"


def _expand_zip(path: Path, w: _Writer) -> None:
    try:
        zf = zipfile.ZipFile(path)
    except OPEN_ERRORS as exc:
        raise ParseError(CORRUPT_FILE, f"the zip archive cannot be opened ({type(exc).__name__})") from None
    with zf:
        infos = zf.infolist()
        if len(infos) > w.limits.entries:  # the directory already says so: no need to read on
            raise ParseError(ARCHIVE_LIMIT_EXCEEDED, ENTRIES)
        if any(i.flag_bits & 0x1 for i in infos):
            raise ParseError(ENCRYPTED_FILE, "the zip archive has password-protected entries")
        for info in infos:
            w.entry()
            kind = _zip_kind(info)
            if kind == "dir":
                continue
            if kind == "link":
                w.link()
                continue
            name = clean_name(info.filename)
            if name is None:
                w.refuse(shown_name(info.filename), UNSAFE_ARCHIVE_ENTRY)
                continue
            try:
                with zf.open(info) as stream:
                    w.extract(name, stream)
            except NotImplementedError:  # a compression method zipfile lacks (Deflate64, zstd, PPMd)
                w.refuse(name, UNSUPPORTED_FORMAT)
            except READ_ERRORS:  # bad CRC, broken deflate stream, overlapping entries
                w.refuse(name, CORRUPT_FILE)


# ---------------------------------------------------------------------------------------------------- tar
def _expand_tar(stream: IO[bytes], w: _Writer) -> None:
    """Every regular file of a tar stream, in order. Damage ends the stream: what came before is kept."""
    try:
        tf = tarfile.open(fileobj=stream, mode="r|", encoding="utf-8", errors="surrogateescape")  # noqa: SIM115
    except READ_ERRORS:
        w.result.damaged = True
        return
    with tf:
        while True:
            try:
                info = tf.next()
            except READ_ERRORS:
                w.result.damaged = True
                return
            if info is None:
                return
            w.entry()
            if info.isdir():
                continue
            if not info.isreg():
                w.link()
                continue
            name = clean_name(info.name)
            if name is None:
                w.refuse(shown_name(info.name), UNSAFE_ARCHIVE_ENTRY)
                continue
            data = tf.extractfile(info)
            if data is None:  # not reached for regular files
                continue
            try:
                w.extract(name, data)
            except READ_ERRORS:
                w.result.damaged = True
                return


# ----------------------------------------------------------------------------------- single compressed file
class _Joined(io.RawIOBase):
    """``head`` and then the rest of ``tail``: a stream read from its start after peeking at it.

    Reads ``tail`` with ``read1`` (what is decompressed so far): ``read(n)`` waits for all ``n`` bytes, so a stream
    that breaks off would lose the data before the break, members already complete included.
    """

    def __init__(self, head: bytes, tail: io.BufferedIOBase) -> None:
        self._head = head
        self._tail = tail

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: WriteableBuffer, /) -> int:
        view = memoryview(buffer).cast("B")
        if self._head:
            n = min(len(view), len(self._head))
            view[:n] = self._head[:n]
            self._head = self._head[n:]
            return n
        data = self._tail.read1(len(view))
        view[: len(data)] = data
        return len(data)


def _decompressor(path: Path, fmt: str) -> io.BufferedIOBase:
    if fmt == "gzip":
        return gzip.GzipFile(path, "rb")
    if fmt == "bzip2":
        return bz2.BZ2File(path, "rb")
    if fmt == "xz":
        return lzma.LZMAFile(path, "rb")
    return zstd.ZstdFile(path, "rb")


def _read_up_to(stream: _Readable, n: int) -> bytes:
    data = b""
    while len(data) < n and (block := stream.read(n - len(data))):
        data += block
    return data


def looks_like_tar(head: bytes) -> bool:
    """A valid tar header first (an all-zero block is not one: see ``_expand_compressed``)."""
    if len(head) < TAR_BLOCK or head[:TAR_BLOCK] == bytes(TAR_BLOCK):
        return False
    try:
        tarfile.TarInfo.frombuf(head[:TAR_BLOCK], "utf-8", "surrogateescape")
    except tarfile.HeaderError:
        return False
    return True


def _expand_compressed(path: Path, fmt: str, w: _Writer) -> None:
    name = gzip_name(path) if fmt == "gzip" else None
    with _decompressor(path, fmt) as raw:
        try:
            head = _read_up_to(raw, TAR_BLOCK)
            if head == bytes(TAR_BLOCK):  # an empty .tar.gz, or zeros (then a member, metered like any other)
                head += _read_up_to(raw, TAR_RECORD)
                if len(head) <= TAR_RECORD and head.count(0) == len(head):
                    return
        except READ_ERRORS as exc:
            raise ParseError(CORRUPT_FILE, f"the {fmt} data is damaged ({type(exc).__name__})") from None
        stream = io.BufferedReader(_Joined(head, raw), CHUNK)
        if looks_like_tar(head):  # .tar.gz, .tgz, .tar.zst …: the tar's members, in one step
            _expand_tar(stream, w)
            return
        w.entry()
        try:
            w.extract(name, stream)
        except READ_ERRORS as exc:
            raise ParseError(CORRUPT_FILE, f"the {fmt} data is damaged ({type(exc).__name__})") from None


# ------------------------------------------------------------------------------------------------- 7z, rar
def bsdtar() -> str | None:
    """libarchive's tar: ``bsdtar`` on Linux (Debian ``libarchive-tools``); Windows 10+ ships it as ``tar.exe``."""
    found = shutil.which("bsdtar")
    if found:
        return found
    if sys.platform == "win32":
        tar = Path(os.environ.get("SYSTEMROOT", r"C:\Windows")) / "System32" / "tar.exe"
        if tar.is_file():
            return str(tar)
    return None


def tool_env() -> dict[str, str]:
    env = {"LANG": "C.UTF-8", "LC_ALL": "C.UTF-8", "PATH": os.environ.get("PATH", "/usr/bin:/bin")}
    if sys.platform == "win32":
        env["SYSTEMROOT"] = os.environ.get("SYSTEMROOT", r"C:\Windows")
    return env


def _expand_libarchive(path: Path, fmt: str, w: _Writer) -> None:
    tool = bsdtar()
    if tool is None:
        raise ParseError(UNSUPPORTED_FORMAT, f"no reader for {NAMES[fmt]} archives is installed")
    # bsdtar's messages, in the one directory that must be writable (never listed: members are m000001, …).
    with tempfile.TemporaryFile(dir=w.out) as err:
        # "@archive" copies the archive's entries, never files from disk; pax keeps names and sizes exact.
        proc = subprocess.Popen(  # noqa: S603 - fixed arguments, the archive is a path the sandbox chose
            [tool, "-c", "-f", "-", "--format", "pax", f"@{path}"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=err,
            env=tool_env(),
        )
        if proc.stdout is None:  # not reached: stdout is a pipe
            raise OutputError("no pipe")
        try:
            with proc.stdout:
                _expand_tar(proc.stdout, w)
                tail = len(proc.stdout.read(TAIL_LIMIT + 1))  # the padding, or what is left after damage
        except BaseException:
            proc.kill()
            proc.wait()
            raise
        if tail > TAIL_LIMIT:  # the tar stream broke off before bsdtar finished
            proc.kill()
            proc.wait()
            w.result.damaged = True
            return
        if proc.wait() == 0:
            # Random bytes after a RAR signature sometimes read as an empty archive: no entry at all is damage.
            w.result.damaged = w.result.damaged or w.result.entries == 0
            return
        err.seek(0)
        message = err.read(STDERR_LIMIT).decode("utf-8", "replace").lower()
    if any(word in message for word in ("encrypt", "password", "passphrase")):
        raise ParseError(ENCRYPTED_FILE, f"the {NAMES[fmt]} archive has password-protected entries")
    if not w.result.members and ("unsupported" in message or "not supported" in message):
        raise ParseError(UNSUPPORTED_FORMAT, f"the {NAMES[fmt]} archive uses a method libarchive cannot read")
    w.result.damaged = True


# -------------------------------------------------------------------------------------------------- entry
def expand(path: Path, fmt: str, out: Path, limits: Limits) -> Expansion:
    """Extract one level of the archive at ``path`` into ``out`` (which must exist and be empty)."""
    w = _Writer(out, limits)
    if fmt == "zip":
        _expand_zip(path, w)
    elif fmt == "tar":
        with path.open("rb") as fh:
            _expand_tar(fh, w)
    elif fmt in COMPRESSED:
        _expand_compressed(path, fmt, w)
    elif fmt in VIA_LIBARCHIVE:
        _expand_libarchive(path, fmt, w)
    elif fmt in MAIL_FORMATS:
        from parse_worker.formats.email import expand_mail  # it imports this module

        expand_mail(path, fmt, w)
    else:
        raise ParseError(UNSUPPORTED_FORMAT, f"{fmt} is not an archive format")
    if w.result.damaged and not w.result.members:
        raise ParseError(CORRUPT_FILE, f"the {NAMES.get(fmt, fmt)} archive cannot be read")
    return w.result


# ----------------------------------------------------------------------------------------- trust boundary
class InvalidExpansionError(ValueError):
    """An expansion description (from the sandbox) is malformed or exceeds what was allowed."""


def _count(value: Any) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise InvalidExpansionError("malformed counts")
    return value


def expansion_from_dict(value: Any, limits: Limits) -> Expansion:
    """Check a description that crossed the sandbox boundary; nothing in it is trusted."""
    if not isinstance(value, dict):
        raise InvalidExpansionError("not an object")
    raw, damaged = value.get("members"), value.get("damaged")
    if not isinstance(raw, list) or not isinstance(damaged, bool):
        raise InvalidExpansionError("malformed expansion")
    entries, links = _count(value.get("entries")), _count(value.get("links"))
    members: list[Member] = []
    for item in raw:
        if not isinstance(item, dict) or set(item) != {"name", "file", "size", "refused"}:
            raise InvalidExpansionError("malformed member")
        name, file, size, refused = item["name"], item["file"], item["size"], item["refused"]
        if name is not None and (not isinstance(name, str) or not 0 < len(name) <= MAX_NAME):
            raise InvalidExpansionError("invalid member name")
        if not isinstance(size, int) or isinstance(size, bool) or size < 0:
            raise InvalidExpansionError("invalid member size")
        if refused is None:
            if not isinstance(file, str) or not MEMBER_FILE.match(file):
                raise InvalidExpansionError("invalid member file")
        elif refused not in REFUSALS or file is not None or size or name is None:
            raise InvalidExpansionError("invalid refusal")
        members.append(Member(name, file, size, refused))
    files = [m.file for m in members if m.file]
    if len(set(files)) != len(files):
        raise InvalidExpansionError("duplicate member files")
    result = Expansion(members, entries, links, damaged)
    if entries > limits.entries or len(members) > entries or result.bytes > limits.bytes:
        raise InvalidExpansionError("the expansion exceeds its limits")
    return result

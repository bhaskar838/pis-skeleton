"""Magic-byte sniffing (P1-T2b, ADR-0015): what a landed file really is, whatever its name says.

The result is a format ID from ``MIME`` (closed list, mapped to parser families by the registry in P1-T3a) plus
flags (``encrypted``, ``macros``, ``corrupt``) and, for text, an encoding hint from a byte-order mark or the UTF-16
byte pattern. Only reads what it needs through ``ByteSource.read_at``: the first 64 KiB, and for ZIP and OLE2
containers their directories, all under a byte budget, so a 20 GB file costs a few range requests.

Order of checks: containers (ZIP: OOXML / ODF / iWork / bacpac / EPUB / plain; OLE2: xls / doc / ppt / msg /
encrypted Office) → binary signatures → text (BOM, UTF-16, EBCDIC, then content markers, then whether it is laid out
for a printer: ``parse_worker.printout``). The extension is used only to choose between text formats that share the
same bytes (``.yaml``, ``.iif``, ``.sql``, ``.log``, ``.cpy``); it never turns binary into text or one binary format
into another.

Pure Python on purpose (no libmagic): the same answer on Windows dev machines, CI and the Linux image, and
libmagic's generic answers (``application/zip``, ``text/plain``) would need this disambiguation anyway.
"""

from __future__ import annotations

import io
import json
import re
import struct
import zipfile
import zlib
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from dcs_contracts.workflows import TALLY_BUNDLE
from parse_worker.contracts import SniffResult
from parse_worker.printout import looks_printed, without_codes

if TYPE_CHECKING:
    from _typeshed import WriteableBuffer

HEAD = 64 * 1024
BLOCK = 64 * 1024
BUDGET = 32 * 1024 * 1024  # most bytes one sniff may read (container directories included)
_CACHE_BLOCKS = 128
_DIRECT_READ = 1024 * 1024  # larger reads skip the block cache

ENCRYPTED, MACROS, CORRUPT = "encrypted", "macros", "corrupt"

# format ID -> MIME type. Every ID ``sniff`` can return is here.
MIME: dict[str, str] = {
    # containers
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "xlsb": "application/vnd.ms-excel.sheet.binary.macroenabled.12",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "ods": "application/vnd.oasis.opendocument.spreadsheet",
    "odt": "application/vnd.oasis.opendocument.text",
    "odp": "application/vnd.oasis.opendocument.presentation",
    "numbers": "application/vnd.apple.numbers",
    "iwork": "application/vnd.apple.iwork",
    "bacpac": "application/vnd.microsoft.bacpac",
    "epub": "application/epub+zip",
    "tally-bundle": TALLY_BUNDLE,
    "zip": "application/zip",
    "xls": "application/vnd.ms-excel",
    "doc": "application/msword",
    "ppt": "application/vnd.ms-powerpoint",
    "msg": "application/vnd.ms-outlook",
    "office-encrypted": "application/x-ole-storage",
    "ole": "application/x-ole-storage",
    # binary data
    "pdf": "application/pdf",
    "parquet": "application/vnd.apache.parquet",
    "avro": "application/avro",
    "orc": "application/vnd.apache.orc",
    "arrow": "application/vnd.apache.arrow.file",
    "feather": "application/vnd.apache.arrow.file",
    "sqlite": "application/vnd.sqlite3",
    "mdb": "application/x-msaccess",
    "accdb": "application/x-msaccess",
    "dbf": "application/x-dbf",
    "sav": "application/x-spss-sav",
    "sas7bdat": "application/x-sas-data",
    "xpt": "application/x-sas-xport",
    "dta": "application/x-stata-dta",
    "pgdump": "application/x-postgresql-dump",
    "mssql-bak": "application/x-mssql-backup",
    "pst": "application/vnd.ms-outlook-pst",
    "png": "image/png",
    "jpeg": "image/jpeg",
    "tiff": "image/tiff",
    "gif": "image/gif",
    "bmp": "image/bmp",
    "webp": "image/webp",
    "heic": "image/heic",
    "avif": "image/avif",
    "media": "application/octet-stream",
    "gzip": "application/gzip",
    "bzip2": "application/x-bzip2",
    "xz": "application/x-xz",
    "zstd": "application/zstd",
    "7z": "application/x-7z-compressed",
    "rar": "application/vnd.rar",
    "tar": "application/x-tar",
    "executable": "application/x-executable",
    "binary": "application/octet-stream",
    "empty": "application/x-empty",
    # text
    "text": "text/plain",
    "printed": "text/plain",
    "json": "application/json",
    "ndjson": "application/x-ndjson",
    "xml": "application/xml",
    "yaml": "application/yaml",
    "html": "text/html",
    "rtf": "application/rtf",
    "spreadsheetml": "application/xml",
    "tally-xml": "application/xml",
    "tally-json": "application/json",
    "camt053": "application/xml",
    "ofx": "application/x-ofx",
    "qif": "application/qif",
    "iif": "text/plain",
    "mt940": "text/plain",
    "vcard": "text/vcard",
    "icalendar": "text/calendar",
    "eml": "message/rfc822",
    "mbox": "application/mbox",
    "sql": "application/sql",
    "log": "text/plain",
    "copybook": "text/plain",
    "script": "text/plain",
    "ebcdic-text": "text/plain",
}

# Text formats that share their bytes with plain text; only these may come from the extension.
TEXT_BY_EXTENSION: dict[str, str] = {
    ".yaml": "yaml",
    ".yml": "yaml",
    ".iif": "iif",
    ".sql": "sql",
    ".log": "log",
    ".cpy": "copybook",
}

_EXTENSION_RE = re.compile(r"\.[a-z0-9]{1,15}$")


def extension_of(filename: str | None) -> str | None:
    """Lower-case last suffix (``.csv``), or None. Path segments are ignored."""
    if not filename:
        return None
    name = filename.replace("\\", "/").rsplit("/", 1)[-1].lower()
    match = _EXTENSION_RE.search(name)
    return match.group(0) if match and match.start() > 0 else None


# ----------------------------------------------------------------------------------------------- byte access
class ByteSource(Protocol):
    size: int

    def read_at(self, offset: int, length: int) -> bytes: ...


@dataclass
class BytesSource:
    data: bytes
    size: int = field(init=False)

    def __post_init__(self) -> None:
        self.size = len(self.data)

    def read_at(self, offset: int, length: int) -> bytes:
        return self.data[offset : offset + length]


@dataclass
class FileSource:
    """A local file: archive members on the worker (P1-T8a)."""

    path: Path
    size: int = field(init=False)

    def __post_init__(self) -> None:
        self.size = self.path.stat().st_size

    def read_at(self, offset: int, length: int) -> bytes:
        if length <= 0 or offset >= self.size:
            return b""
        with self.path.open("rb") as fh:
            fh.seek(offset)
            return fh.read(length)


class BudgetExceededError(Exception):
    """A container's directory is larger than a sniff may read."""


class RangeFile(io.RawIOBase):
    """A seekable, read-only file over a ``ByteSource`` with a small block cache and a byte budget.

    Lets ``zipfile`` and ``olefile`` read directories of objects in S3 without downloading them.
    """

    def __init__(self, source: ByteSource, budget: int = BUDGET) -> None:
        super().__init__()
        self._src = source
        self._pos = 0
        self._budget = budget
        self.fetched = 0
        self._cache: OrderedDict[int, bytes] = OrderedDict()

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self._pos

    @property
    def size(self) -> int:
        return self._src.size

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        base = {io.SEEK_SET: 0, io.SEEK_CUR: self._pos, io.SEEK_END: self._src.size}[whence]
        if base + offset < 0:
            raise OSError("negative seek position")  # what real files raise; zipfile expects OSError
        self._pos = base + offset
        return self._pos

    def readinto(self, buffer: WriteableBuffer, /) -> int:
        view = memoryview(buffer).cast("B")
        data = self.read_at(self._pos, view.nbytes)
        view[: len(data)] = data
        self._pos += len(data)
        return len(data)

    def _fetch(self, offset: int, length: int) -> bytes:
        if self.fetched + length > self._budget:
            raise BudgetExceededError(f"sniff budget of {self._budget} bytes exceeded")
        self.fetched += length
        return self._src.read_at(offset, length)

    def read_at(self, offset: int, length: int) -> bytes:
        length = max(0, min(length, self._src.size - offset))
        if length == 0:
            return b""
        if length >= _DIRECT_READ:
            return self._fetch(offset, length)
        first, last = offset // BLOCK, (offset + length - 1) // BLOCK
        missing = [i for i in range(first, last + 1) if i not in self._cache]
        if missing:  # one request for the missing run (blocks are contiguous between first and last)
            lo, hi = missing[0] * BLOCK, min((missing[-1] + 1) * BLOCK, self._src.size)
            data = self._fetch(lo, hi - lo)
            for i in missing:
                self._cache[i] = data[i * BLOCK - lo : (i + 1) * BLOCK - lo]
        blob = b"".join(self._cache[i] for i in range(first, last + 1))
        for i in range(first, last + 1):
            self._cache.move_to_end(i)
        while len(self._cache) > _CACHE_BLOCKS:
            self._cache.popitem(last=False)
        start = offset - first * BLOCK
        return blob[start : start + length]


# ------------------------------------------------------------------------------------------------ entry point
def sniff(source: ByteSource, extension: str | None = None, *, budget: int = BUDGET) -> SniffResult:
    if source.size == 0:
        return _result("empty", extension)
    f = RangeFile(source, budget)
    head = f.read_at(0, HEAD)
    for check in _BINARY_CHECKS:
        found = check(head, f)
        if found is not None:
            fmt, flags = found
            return _result(fmt, extension, flags=flags)
    return _sniff_text(head, extension)


def _result(
    fmt: str, extension: str | None, *, encoding: str | None = None, flags: list[str] | None = None
) -> SniffResult:
    return SniffResult(fmt, MIME[fmt], extension, encoding, sorted(set(flags or [])))


Found = tuple[str, list[str]] | None


# ----------------------------------------------------------------------------------------------------- ZIP
_ODF = {
    "application/vnd.oasis.opendocument.spreadsheet": "ods",
    "application/vnd.oasis.opendocument.text": "odt",
    "application/vnd.oasis.opendocument.presentation": "odp",
    "application/epub+zip": "epub",
    TALLY_BUNDLE: "tally-bundle",  # one read of a Tally company, made by DCS itself (ADR-0163)
}


def _zip(head: bytes, f: RangeFile) -> Found:
    if head[:4] not in (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08"):
        return None
    try:
        with zipfile.ZipFile(f) as zf:
            infos = zf.infolist()
            names = {i.filename for i in infos}
            encrypted = any(i.flag_bits & 0x1 for i in infos)
            mimetype = ""
            if "mimetype" in names and not encrypted:
                mimetype = zf.read("mimetype")[:200].decode("ascii", "replace").strip()
    except BudgetExceededError:
        return "zip", []  # a directory this large is an archive, never an office document
    except (
        zipfile.BadZipFile,
        zipfile.LargeZipFile,
        zlib.error,  # a damaged deflate stream in the mimetype member
        NotImplementedError,
        ValueError,
        OSError,
        EOFError,
    ):
        return "zip", [CORRUPT]
    flags = [ENCRYPTED] if encrypted else []
    lower = {n.lower() for n in names}
    if "[content_types].xml" in lower:
        macros = [MACROS] if any(n.endswith("vbaproject.bin") for n in lower) else []
        if any(n.startswith("xl/") for n in lower):
            return ("xlsb" if "xl/workbook.bin" in lower else "xlsx"), flags + macros
        if any(n.startswith("word/") for n in lower):
            return "docx", flags + macros
        if any(n.startswith("ppt/") for n in lower):
            return "pptx", flags + macros
    if mimetype in _ODF:
        return _ODF[mimetype], flags
    if "index/document.iwa" in lower:
        return "iwork", flags
    if "model.xml" in lower and "origin.xml" in lower:
        return "bacpac", flags
    return "zip", flags


# ------------------------------------------------------------------------------------------- OLE2 / CFB
_CFB_MAGIC = bytes.fromhex("d0cf11e0a1b11ae1")


def _ole(head: bytes, f: RangeFile) -> Found:
    if not head.startswith(_CFB_MAGIC):
        return None
    import olefile  # type: ignore[import-untyped]

    try:
        ole = olefile.OleFileIO(f)
    except BudgetExceededError:
        return "ole", []
    except Exception:  # noqa: BLE001 - olefile raises many types (OSError, IndexError, struct.error) on bad input
        return "ole", [CORRUPT]
    try:
        return _classify_ole(ole, f)
    except BudgetExceededError:
        return "ole", []
    except Exception:  # noqa: BLE001 - as above: a malformed directory is a corrupt file, not a worker crash
        return "ole", [CORRUPT]
    finally:
        ole.close()


_MSG_PREFIXES = ("__substg1.0_", "__properties_version1.0", "__nameid_version1.0")
_STREAM = 2  # olefile.STGTY_STREAM


def _classify_ole(ole: Any, f: RangeFile) -> tuple[str, list[str]]:
    kids = {kid.name.lower(): kid for kid in ole.root.kids}
    if "encryptedpackage" in kids and "encryptioninfo" in kids:
        return "office-encrypted", [ENCRYPTED]  # a password-protected OOXML file wrapped in OLE2
    book = kids.get("workbook") or kids.get("book")
    if book is not None and book.entry_type == _STREAM:
        flags = [MACROS] if "_vba_project_cur" in kids else []
        if _xls_encrypted(_stream_head(ole, f, book, 512)):
            flags.append(ENCRYPTED)
        return "xls", flags
    word = kids.get("worddocument")
    if word is not None and word.entry_type == _STREAM:
        flags = [MACROS] if "macros" in kids else []
        if _doc_encrypted(_stream_head(ole, f, word, 32)):
            flags.append(ENCRYPTED)
        return "doc", flags
    if "powerpoint document" in kids:
        return "ppt", []
    if any(name.startswith(_MSG_PREFIXES) for name in kids):
        return "msg", []
    return "ole", []


def _stream_head(ole: Any, f: RangeFile, entry: Any, n: int) -> bytes:
    """The first bytes of a stream, without reading the whole stream (a Workbook can be hundreds of MB)."""
    # Streams below the cutoff live in the mini stream and are small by definition: read them whole.
    if entry.size < ole.minisectorcutoff:
        with ole.openstream([entry.name]) as s:
            data: bytes = s.read(n)
        return data
    return f.read_at(ole.sectorsize * (entry.isectStart + 1), min(n, ole.sectorsize, entry.size))


def _xls_encrypted(data: bytes) -> bool:
    """BIFF8: a FILEPASS record (0x002F) straight after the first BOF (0x0809) means the workbook is encrypted."""
    if len(data) < 8:
        return False
    rec, length = struct.unpack_from("<HH", data, 0)
    if rec != 0x0809 or len(data) < 4 + length + 2:
        return False
    return bool(struct.unpack_from("<H", data, 4 + length)[0] == 0x002F)


def _doc_encrypted(data: bytes) -> bool:
    """Word 97+: FIB flags at offset 0x0A, bit 8 is fEncrypted."""
    if len(data) < 12 or struct.unpack_from("<H", data, 0)[0] != 0xA5EC:
        return False
    return bool(struct.unpack_from("<H", data, 0x0A)[0] & 0x0100)


# -------------------------------------------------------------------------------------- binary signatures
_SAS7BDAT = bytes(12) + bytes.fromhex("c2ea8160b31411cfbd92080009c7318c181f1011")
_DBF_VERSIONS = {0x02, 0x03, 0x04, 0x05, 0x30, 0x31, 0x32, 0x43, 0x63, 0x83, 0x8B, 0x8E, 0xCB, 0xF5, 0xFB}
_DBF_TYPES = set(b"CNLDMFBGPYTIV@O+0WQ")
_HEIF = {b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis", b"mif1", b"msf1"}

# Magic numbers that are plain ASCII ("TAPE", "ORC", ...) also start ordinary text such as a CSV header, so these
# formats additionally need binary bytes right after the magic.
_ASCII_MAGIC = {"parquet", "orc", "arrow", "feather", "sav", "pgdump", "mssql-bak", "pst"}

_PREFIXES: tuple[tuple[bytes, str], ...] = (
    (b"PAR1", "parquet"),
    (b"Obj\x01", "avro"),
    (b"ORC", "orc"),
    (b"ARROW1", "arrow"),
    (b"FEA1", "feather"),
    (b"SQLite format 3\x00", "sqlite"),
    (b"\x00\x01\x00\x00Standard Jet DB\x00", "mdb"),
    (b"\x00\x01\x00\x00Standard ACE DB\x00", "accdb"),
    (b"$FL2", "sav"),
    (b"$FL3", "sav"),
    (_SAS7BDAT, "sas7bdat"),
    (b"HEADER RECORD*******LIB", "xpt"),
    (b"<stata_dta>", "dta"),
    (b"PGDMP", "pgdump"),
    (b"TAPE", "mssql-bak"),  # Microsoft Tape Format: a SQL Server backup
    (b"MSSQLBAK", "mssql-bak"),  # SQL Server 2025's own container: compressed or encrypted backups (ADR-0035)
    (b"!BDN", "pst"),
    (b"\x89PNG\r\n\x1a\n", "png"),
    (b"\xff\xd8\xff", "jpeg"),
    (b"II*\x00", "tiff"),
    (b"MM\x00*", "tiff"),
    (b"GIF87a", "gif"),
    (b"GIF89a", "gif"),
    (b"\x1f\x8b\x08", "gzip"),
    (b"\xfd7zXZ\x00", "xz"),
    (b"\x28\xb5\x2f\xfd", "zstd"),
    (b"7z\xbc\xaf\x27\x1c", "7z"),
    (b"Rar!\x1a\x07", "rar"),
    (b"\x7fELF", "executable"),
    (b"\xfe\xed\xfa\xce", "executable"),
    (b"\xfe\xed\xfa\xcf", "executable"),
    (b"\xce\xfa\xed\xfe", "executable"),
    (b"\xcf\xfa\xed\xfe", "executable"),
    (b"\xca\xfe\xba\xbe", "executable"),  # Mach-O universal binary or Java class
)


def _binary_after(head: bytes, start: int) -> bool:
    return any(b == 0 or b in _CONTROL for b in head[start : start + 256])


def _signature(head: bytes, f: RangeFile) -> Found:
    for prefix, fmt in _PREFIXES:
        if head.startswith(prefix) and (fmt not in _ASCII_MAGIC or _binary_after(head, len(prefix))):
            if fmt == "7z":
                return fmt, _seven_zip_flags(head, f)
            if fmt == "rar":
                return fmt, _rar_flags(head, f)
            return fmt, []
    if b"%PDF-" in head[:1024]:
        return "pdf", []
    if len(head) >= 4 and head[0] in range(104, 116) and head[1] in (1, 2) and head[2] == 1 and head[3] == 0:
        return "dta", []  # Stata 104-115: version, byte order, file type 1, padding
    if head[:3] == b"BZh" and head[3:4] in {bytes([c]) for c in b"123456789"}:
        return "bzip2", []
    if head[257:262] == b"ustar":
        return "tar", []
    if head[4:8] == b"ftyp":
        brand = head[8:12]
        if brand in _HEIF:
            return "heic", []
        return ("avif" if brand in (b"avif", b"avis") else "media"), []
    if head[:4] == b"RIFF" and len(head) >= 12:
        return ("webp" if head[8:12] == b"WEBP" else "media"), []
    if head[:2] == b"BM" and len(head) >= 14 and int.from_bytes(head[2:6], "little") == f.size:
        return "bmp", []
    if _is_pe(head):
        return "executable", []
    if _is_dbf(head, f.size):
        return "dbf", []
    return None


# 7z and RAR: libarchive, which unpacks them (ADR-0024), reports password-protected entries only as "(null)", so
# sniffing reads the headers: the 7z end header, and the first 64 file headers of a RAR archive.
_7Z_AES = bytes.fromhex("06f10701")  # coder ID of 7zAES (AES-256 + SHA-256)
_HEADER_LIMIT = 4 * 1024 * 1024
_RAR5 = b"Rar!" + bytes.fromhex("1a070100")
_RAR_BLOCKS = 64


def _seven_zip_flags(head: bytes, f: RangeFile) -> list[str]:
    """The end header lists every coder, AES included, also when the header itself is encoded."""
    if len(head) < 32:
        return [CORRUPT]
    offset, size = struct.unpack_from("<QQ", head, 12)
    start = 32 + offset
    if size == 0:
        return []  # an empty archive
    if start + size > f.size:
        return [CORRUPT]  # truncated, or one volume of a multi-volume set
    if size > _HEADER_LIMIT:
        return []
    try:
        header = f.read_at(start, size)
    except BudgetExceededError:
        return []
    return [ENCRYPTED] if _7Z_AES in header else []


def _vint(buf: bytes, pos: int) -> tuple[int, int]:
    value = shift = 0
    while pos < len(buf) and shift <= 63:
        byte = buf[pos]
        pos += 1
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return value, pos
        shift += 7
    raise ValueError("truncated vint")


def _rar_flags(head: bytes, f: RangeFile) -> list[str]:
    try:
        return _rar5_flags(f) if head.startswith(_RAR5) else _rar4_flags(f)
    except (ValueError, struct.error, BudgetExceededError):
        return []  # the reader decides


def _rar5_flags(f: RangeFile) -> list[str]:
    pos = 8
    for _ in range(_RAR_BLOCKS):
        start = f.read_at(pos, 16)
        size, body = _vint(start, 4)  # CRC32, then the header size
        if not 0 < size <= 2 * 1024 * 1024:
            return []
        header = f.read_at(pos, body + size)
        if len(header) < body + size:
            return []
        kind, q = _vint(header, body)
        flags, q = _vint(header, q)
        extra = data = 0
        if flags & 0x01:
            extra, q = _vint(header, q)
        if flags & 0x02:
            data, q = _vint(header, q)
        if kind == 4:
            return [ENCRYPTED]  # archive encryption header: names and data are encrypted
        if kind == 2 and _rar5_encrypted_file(
            header, body + size - extra if extra else body + size, body + size
        ):
            return [ENCRYPTED]
        if kind == 5:
            return []  # end of archive
        pos += body + size + data
    return []


def _rar5_encrypted_file(header: bytes, r: int, end: int) -> bool:
    """A file header's extra area: records of (size, type, ...); type 1 is file encryption."""
    while r < end:
        length, after = _vint(header, r)
        record, _ = _vint(header, after)
        if record == 0x01:
            return True
        r = after + length
    return False


def _rar4_flags(f: RangeFile) -> list[str]:
    pos = 7
    for _ in range(_RAR_BLOCKS):
        block = f.read_at(pos, 40)
        if len(block) < 7:
            return []
        kind, flags, size = (
            block[2],
            int.from_bytes(block[3:5], "little"),
            int.from_bytes(block[5:7], "little"),
        )
        if kind == 0x73 and flags & 0x0080:
            return [ENCRYPTED]  # MHD_PASSWORD: every header after this one is encrypted
        if kind == 0x74 and flags & 0x0004:
            return [ENCRYPTED]  # LHD_PASSWORD
        if kind == 0x7B or size < 7:
            return []
        added = int.from_bytes(block[7:11], "little") if flags & 0x8000 and len(block) >= 11 else 0
        if (
            kind == 0x74 and flags & 0x0100 and len(block) >= 36
        ):  # LHD_LARGE: the high half of the packed size
            added += int.from_bytes(block[32:36], "little") << 32
        pos += size + added
    return []


def _is_pe(head: bytes) -> bool:
    if head[:2] != b"MZ" or len(head) < 64:
        return False
    e_lfanew = int.from_bytes(head[0x3C:0x40], "little")
    if 0 < e_lfanew <= len(head) - 4 and head[e_lfanew : e_lfanew + 4] == b"PE\x00\x00":
        return True
    return b"\x00" in head[2:64]  # a DOS executable header, not text that happens to start with "MZ"


def _is_dbf(head: bytes, size: int) -> bool:
    if len(head) < 65 or head[0] not in _DBF_VERSIONS:
        return False
    if not (1 <= head[2] <= 12 and 1 <= head[3] <= 31):
        return False
    records = int.from_bytes(head[4:8], "little")
    header_len = int.from_bytes(head[8:10], "little")
    record_len = int.from_bytes(head[10:12], "little")
    if header_len < 65 or record_len < 1 or header_len > size or header_len + records * record_len > size + 1:
        return False
    pos = 32
    while pos < min(header_len, len(head)):
        if head[pos] == 0x0D:
            return pos > 32  # at least one field descriptor before the terminator
        if pos + 32 > len(head) or head[pos + 11] not in _DBF_TYPES:
            return False
        pos += 32
    return False


_BINARY_CHECKS: tuple[Callable[[bytes, RangeFile], Found], ...] = (_zip, _ole, _signature)


# ------------------------------------------------------------------------------------------------------- text
_BOMS: tuple[tuple[bytes, str], ...] = (
    (b"\xef\xbb\xbf", "utf-8-sig"),
    (b"\xff\xfe\x00\x00", "utf-32-le"),
    (b"\x00\x00\xfe\xff", "utf-32-be"),
    (b"\xff\xfe", "utf-16-le"),
    (b"\xfe\xff", "utf-16-be"),
)
_EBCDIC_TEXT = frozenset(  # code page 037: space, CR/NL/LF, punctuation, a-z, A-Z, 0-9
    [
        *(0x40, 0x0D, 0x15, 0x25),
        *range(0x4A, 0x51),
        *range(0x5A, 0x62),
        *range(0x6A, 0x70),
        *range(0x79, 0x80),
        *range(0x81, 0x8A),
        *range(0x91, 0x9A),
        *range(0xA2, 0xAA),
        *range(0xC1, 0xCA),
        *range(0xD1, 0xDA),
        *range(0xE2, 0xEA),
        *range(0xF0, 0xFA),
    ]
)
_CONTROL = frozenset(set(range(32)) - {9, 10, 12, 13, 27} | {0x7F})

_HEADER_LINE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]*:")
_MAIL_TRACE = {"received", "return-path", "message-id", "mime-version", "delivered-to"}
_MAIL_ADDRESS = {"from", "to", "subject", "date"}
_MBOX_FROM = re.compile(r"^From \S+ .*\d{4}")
_IIF_HEADER = re.compile(r"^!(TRNS|SPL|ENDTRNS|ACCNT|HDR|VEND|CUST|INVITEM|CLASS|EMP|OTHERNAME|TIMEACT)\b")
_SQL_BANNER = re.compile(r"--\s*(mysql|mariadb|postgresql database) dump|pg_dump|/\*!40\d{3} set ", re.I)
_SQL_STATEMENT = re.compile(
    r"^(create|drop|alter)\s+(table|database|schema|view|index|unique|sequence|type|extension|function)\b"
    r"|^insert\s+into\b|^copy\s+\S+.*\bfrom\s+stdin|^set\s+(names\b|\w+\s*=)|^use\s+[`\"\[]?\w|^begin\s+transaction\b",
    re.I | re.M,
)
_YAML_KEY = re.compile(r"^[A-Za-z_][\w .-]*:(\s|$)", re.M)


def _sniff_text(head: bytes, extension: str | None) -> SniffResult:
    encoding: str | None = None
    codes = 0
    for bom, name in _BOMS:
        if head.startswith(bom):
            encoding = name
            break
    if encoding is None:
        encoding = _utf16_without_bom(head)
    if encoding is None:
        if _looks_ebcdic(head):
            return _result("ebcdic-text", extension)
        if 0x1B in head:  # a printer's codes may be any bytes; what is left of a report is text
            plain, taken = without_codes(head)
            if taken.found and taken.stray <= len(plain) * 0.01:
                head, codes = plain, taken.found
        if b"\x00" in head or sum(1 for b in head if b in _CONTROL) > len(head) * 0.05:
            return _result("binary", extension)
    codec = "utf-8" if encoding is None else encoding
    text = head.decode(codec, "replace").lstrip("﻿ \t\r\n")
    fmt = _text_format(text)
    if fmt == "text" and extension in TEXT_BY_EXTENSION:
        fmt = TEXT_BY_EXTENSION[extension]
    if fmt == "text" and looks_printed(head.decode(codec, "replace"), extension, codes):
        fmt = "printed"
    return _result(fmt, extension, encoding=encoding)


def _utf16_without_bom(head: bytes) -> str | None:
    sample = head[:4096]
    pairs = len(sample) // 2
    if pairs < 8:
        return None
    even = sum(1 for i in range(0, pairs * 2, 2) if sample[i] == 0)
    odd = sum(1 for i in range(1, pairs * 2, 2) if sample[i] == 0)
    if odd >= pairs * 0.4 and even <= pairs * 0.05:
        return "utf-16-le"
    if even >= pairs * 0.4 and odd <= pairs * 0.05:
        return "utf-16-be"
    return None


def _looks_ebcdic(head: bytes) -> bool:
    sample = head[:8192]
    if len(sample) < 64:
        return False
    n = len(sample)
    in_set = sum(1 for b in sample if b in _EBCDIC_TEXT)
    return in_set >= n * 0.9 and sample.count(0x40) >= n * 0.03 and sample.count(0x20) <= n * 0.01


def _text_format(text: str) -> str:
    low = text[:8192].lower()
    if low.startswith("{\\rtf"):
        return "rtf"
    if low.startswith("ofxheader:"):
        return "ofx"
    if low.startswith("<"):
        return _markup_format(low)
    if low.startswith("{1:") and _is_mt940(low):  # a SWIFT message, not JSON
        return "mt940"
    if low.startswith(("{", "[")):
        return _json_format(text)
    if low.startswith("begin:vcard"):
        return "vcard"
    if low.startswith("begin:vcalendar"):
        return "icalendar"
    if low.startswith("#!"):
        return "script"
    first = text.split("\n", 1)[0].rstrip("\r")
    if _MBOX_FROM.match(first):
        return "mbox"
    if _is_email(text):
        return "eml"
    if low.startswith(("!type:", "!account", "!option:", "!clear:")):
        return "qif"
    if _IIF_HEADER.match(first.upper()):
        return "iif"
    if _is_mt940(low):
        return "mt940"
    if _is_sql(low):
        return "sql"
    if low.startswith("%yaml") or (first.strip() == "---" and _YAML_KEY.search(text[:4096])):
        return "yaml"
    return "text"


def _markup_format(low: str) -> str:
    if "<?ofx" in low or "<ofx>" in low:
        return "ofx"
    if "urn:iso:std:iso:20022:tech:xsd:camt.053" in low:
        return "camt053"
    if "<envelope" in low and ("tallymessage" in low or "tallyrequest" in low):
        return "tally-xml"
    if "<!doctype html" in low or re.search(r"<html[\s>]", low[:4096]):
        return "html"
    if 'progid="excel.sheet"' in low or "urn:schemas-microsoft-com:office:spreadsheet" in low:
        return "spreadsheetml"
    if low.startswith("<?xml") or re.match(r"<[a-z_!?]", low):
        return "xml"
    return "text"


def _json_format(text: str) -> str:
    """JSON Lines when the first line is a whole JSON object and most of the first lines are JSON (one bad line
    is quarantined by the parser, not a reason to read the file as one broken document). A TallyPrime export
    (native JSON: its objects in a ``tallymessage`` array) is ``tally-json``."""
    if '"tallymessage"' in text[:8192].lower():
        return "tally-json"
    lines = [ln.strip() for ln in text.splitlines()]
    complete = [ln for ln in lines[:-1] if ln][:5]  # the last line may be cut off by the sample
    if len(complete) < 2 or not complete[0].startswith("{"):
        return "json"
    valid = 0
    for n, ln in enumerate(complete):
        try:
            json.loads(ln)
        except ValueError:
            if n == 0:
                return "json"  # a pretty-printed document starts with a lone "{"
            continue
        valid += 1
    return "ndjson" if 2 * valid > len(complete) else "json"


def _is_email(text: str) -> bool:
    names: set[str] = set()
    for line in text.splitlines()[:80]:
        if not line.strip():
            break
        if line[0] in " \t":
            continue  # folded header
        if not _HEADER_LINE.match(line):
            return False
        names.add(line.split(":", 1)[0].lower())
    return len(names) >= 3 and bool(names & _MAIL_TRACE) and bool(names & _MAIL_ADDRESS)


def _is_mt940(low: str) -> bool:
    if "{2:o940" in low or "{2:i940" in low:
        return True
    lines = low[:4096].splitlines()
    return any(ln.startswith(":20:") for ln in lines[:15]) and any(ln.startswith(":25:") for ln in lines)


def _is_sql(low: str) -> bool:
    if _SQL_BANNER.search(low[:4096]):
        return True
    body = "\n".join(
        ln.strip()
        for ln in low[:16384].splitlines()
        if ln.strip() and not ln.strip().startswith(("--", "/*", "#"))
    )
    first = body.split("\n", 1)[0] if body else ""
    return bool(first) and bool(_SQL_STATEMENT.match(first))

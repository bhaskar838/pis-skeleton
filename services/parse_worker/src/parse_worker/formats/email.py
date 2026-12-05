"""E-mail files (P1-T7c, SPEC §5.7 "Email", ADR-0032): ``.eml``, Outlook ``.msg``, ``.mbox``, Outlook ``.pst``/``.ost``.

An e-mail file is a container, like an archive: the worker's archive step (ADR-0024) expands it in the sandbox (op
``expand``) and its attachments come back as members, which are scanned, routed and parsed like any received file
("attachments re-enter the pipeline"). An attached e-mail is a member too, and is expanded in turn.

* **Messages** (parser ``email``, for ``.eml``, ``.msg`` and ``.mbox``): one row per message, its **headers only**:
  ``message_id``, ``date``, ``from``, ``sender``, ``reply_to``, ``to``, ``cc``, ``bcc``, ``subject``,
  ``in_reply_to``, ``references``, ``attachments`` (how many) and ``attachment_names`` (one per line). Message bodies
  are not read (SPEC §8.6: off by default; the per-source opt-in is P1-Q7). Values as received (plan D8): dates as
  written, addresses as written; encoded words (``=?utf-8?b?…?=``) are decoded, folded lines unfolded.
  Rows locate as ``message=12``.
* **Attachments** (``expand_mail``): every part with a file name or an ``attachment`` disposition, and every attached
  e-mail (``message/rfc822``, written as ``.eml``). In an mbox they are named ``message 12/invoice.pdf``; in a
  single message, by their own name. A part without a name is ``attachment 2``. Inline text and HTML bodies are not
  attachments. An Outlook item attached to an Outlook item cannot be written out as a file: it is refused
  (``UNSUPPORTED_FORMAT``) and counted.
* **Outlook ``.msg``:** read with ``olefile`` (BSD; ``extract-msg`` is GPL). The headers come from the message's
  transport headers when it kept them (``PR_TRANSPORT_MESSAGE_HEADERS``), otherwise from its MAPI properties
  (subject, sender, display To/Cc/Bcc, submit time as ISO 8601 UTC, message ID).
* **Outlook ``.pst``/``.ost``:** ``readpst`` (libpst, run as a separate program) writes each folder as an mbox, and
  contacts and calendars as vCard and iCalendar; those files are the members, read in turn. A PST has no table of its
  own. Its output is counted against the archive limits once written; the job's disk and file-size limits bound it
  while it runs.

Errors carry exception type names and counts, never names or bytes from the message.
"""

from __future__ import annotations

import email
import email.errors
import email.header
import email.message
import email.policy
import io
import mailbox
import mimetypes
import re
import shutil
import struct
import subprocess
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.generator import BytesGenerator
from pathlib import Path
from typing import TYPE_CHECKING, Any

import olefile  # type: ignore[import-untyped]

from parse_worker.contracts import (
    CORRUPT_FILE,
    NO_TABLES_FOUND,
    UNSAFE_ARCHIVE_ENTRY,
    UNSUPPORTED_FORMAT,
    SniffResult,
)
from parse_worker.formats.archive import MAIL_FORMATS, clean_name, tool_env
from parse_worker.formats.base import (
    ExtractedTable,
    ParseError,
    ParseSource,
    TableMeta,
    record_batches,
    row_locator,
)

if TYPE_CHECKING:
    from parse_worker.formats.archive import _Writer

MAIL_PARSER = "email"
MESSAGE_FORMATS = frozenset({"eml", "msg", "mbox"})  # e-mail files with a messages table of their own
COLUMNS = [
    "message_id",
    "date",
    "from",
    "sender",
    "reply_to",
    "to",
    "cc",
    "bcc",
    "subject",
    "in_reply_to",
    "references",
    "attachments",
    "attachment_names",
]
HEADERS = {
    "message_id": "Message-ID",
    "date": "Date",
    "from": "From",
    "sender": "Sender",
    "reply_to": "Reply-To",
    "to": "To",
    "cc": "Cc",
    "bcc": "Bcc",
    "subject": "Subject",
    "in_reply_to": "In-Reply-To",
    "references": "References",
}
COMPAT = email.policy.compat32
READPST_TIMEOUT_S = 3600
_FOLD = re.compile(r"\r?\n[ \t]+")
# An unnamed attachment's extension, from its content type: Python's own table, never the machine's (the same names
# everywhere), and a few types it lacks.
_TYPES = mimetypes.MimeTypes()
for _type, _ext in (
    ("text/calendar", ".ics"),
    ("text/vcard", ".vcf"),
    ("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", ".xlsx"),
    ("application/vnd.openxmlformats-officedocument.wordprocessingml.document", ".docx"),
    ("application/vnd.openxmlformats-officedocument.presentationml.presentation", ".pptx"),
):
    _TYPES.add_type(_type, _ext)
_READ_ERRORS = (OSError, ValueError, EOFError, IndexError, KeyError, TypeError, AssertionError, struct.error)


def _extension(content_type: str) -> str:
    return _TYPES.guess_extension(content_type.strip().lower()) or ""


# --------------------------------------------------------------------------------------------------- headers
def _utf8(value: str) -> str:
    """8-bit header bytes, which the parser keeps as surrogates, read as UTF-8 (RFC 6532; anything else replaced)."""
    return value.encode("utf-8", "surrogateescape").decode("utf-8", "replace")


def _printable(text: str) -> str:
    return "".join("�" if (ord(c) < 32 and c not in "\n\t") or ord(c) == 127 else c for c in text)


def _shown(value: str | None) -> str | None:
    """A value from the file as the table shows it: valid, printable text; ``None`` when empty."""
    return (_printable(_utf8(value)).strip() or None) if value else None


def header_text(raw: str) -> str:
    """A header as a reader sees it: unfolded, encoded words decoded; the raw value when they cannot be."""
    unfolded = _FOLD.sub(" ", _utf8(raw)).strip()
    try:
        decoded = str(email.header.make_header(email.header.decode_header(unfolded)))
    except (LookupError, UnicodeError, ValueError, email.errors.HeaderParseError):
        decoded = unfolded
    return _printable(decoded)


def header_values(msg: email.message.Message) -> dict[str, str | None]:
    """The messages-table headers, from the raw values (a header given twice keeps both, one per line)."""
    raw: dict[str, list[str]] = {}
    for name, value in msg.raw_items():
        raw.setdefault(name.lower(), []).append(str(value))
    values: dict[str, str | None] = {}
    for column, name in HEADERS.items():
        texts = [header_text(v) for v in raw.get(name.lower(), []) if v.strip()]
        values[column] = "\n".join(texts) or None
    return values


# ------------------------------------------------------------------------------------------- attachments
@dataclass
class Attachment:
    name: str | None  # as the message names it, ``None`` when it does not
    data: bytes | None  # ``None``: it cannot be written out (an Outlook item inside an Outlook item)
    extension: str = ""  # for an unnamed part: from its content type


def _part_name(part: email.message.Message) -> str | None:
    try:
        name = part.get_filename()
    except (LookupError, UnicodeError, ValueError):
        return None
    return header_text(name) if name else None


def mime_attachments(msg: email.message.Message, *, content: bool = True) -> list[Attachment]:
    """The attachments of one message: parts with a name or an attachment disposition, and attached messages.
    An attached message is not opened here: its own attachments are found when it is expanded in turn. Without
    ``content`` only names are found (the messages table), nothing is decoded."""
    found: list[Attachment] = []

    def walk(part: email.message.Message, top: bool) -> None:
        ctype = part.get_content_type()
        if ctype == "message/rfc822" and not top:
            inner = part.get_payload()
            body = inner[0] if isinstance(inner, list) and inner else None
            if isinstance(body, email.message.Message):
                found.append(Attachment(_part_name(part), _message_bytes(body) if content else b"", ".eml"))
            return
        if part.is_multipart():
            payload = part.get_payload()
            for sub in payload if isinstance(payload, list) else []:
                if isinstance(sub, email.message.Message):
                    walk(sub, False)
            return
        if top:
            return  # a single-part message is its body
        name = _part_name(part)
        disposition = (part.get_content_disposition() or "").lower()
        if name is None and disposition != "attachment":
            return  # an inline body (text, HTML)
        data: Any = b""
        if content:
            try:
                data = part.get_payload(decode=True)
            except (ValueError, TypeError, AssertionError):
                data = None
        if not isinstance(data, bytes):
            data = b""
        found.append(Attachment(name, data, _extension(ctype)))

    walk(msg, True)
    return found


def _message_bytes(msg: email.message.Message) -> bytes:
    out = io.BytesIO()
    BytesGenerator(out, mangle_from_=False, policy=COMPAT).flatten(msg)
    return out.getvalue()


def _member_name(prefix: str, attachment: Attachment, index: int) -> str:
    base = clean_name(attachment.name.replace("/", "_").replace("\\", "_")) if attachment.name else None
    if base is None:  # unnamed, or a name that is only dots
        base = f"attachment {index}{attachment.extension}"
    return f"{prefix}{base}"


def _write(w: _Writer, prefix: str, attachments: list[Attachment]) -> None:
    for index, attachment in enumerate(attachments, start=1):
        w.entry()
        name = _member_name(prefix, attachment, index)
        if attachment.data is None:
            w.refuse(name, UNSUPPORTED_FORMAT)
        else:
            w.extract(name, io.BytesIO(attachment.data))


# ------------------------------------------------------------------------------------------------ mbox / eml
def _parse_bytes(data: bytes) -> email.message.Message:
    return email.message_from_bytes(data, policy=COMPAT)


def mbox_messages(path: Path) -> Iterator[email.message.Message]:
    """Each message of an mbox, in order. ``mailbox`` keeps only offsets in memory, one message at a time."""
    box = mailbox.mbox(path, create=False)
    try:
        for key in box.iterkeys():
            yield _parse_bytes(box.get_bytes(key))
    finally:
        box.close()


def _eml(path: Path) -> email.message.Message:
    with path.open("rb") as fh:
        return email.message_from_binary_file(fh, policy=COMPAT)


# ------------------------------------------------------------------------------------------------------- msg
_SUBSTG = "__substg1.0_"
_PT_UNICODE, _PT_STRING8, _PT_BINARY, _PT_SYSTIME = 0x001F, 0x001E, 0x0102, 0x0040
_TAGS = {  # MAPI property ID → messages column (strings)
    0x0037: "subject",
    0x0E04: "to",
    0x0E03: "cc",
    0x0E02: "bcc",
    0x1035: "message_id",
    0x1042: "in_reply_to",
}
_FILETIME_EPOCH = datetime(1601, 1, 1, tzinfo=UTC)


class OutlookMessage:
    """One ``.msg`` file (or one attachment storage of it) through ``olefile``."""

    def __init__(self, ole: olefile.OleFileIO, root: list[str] | None = None) -> None:
        self.ole = ole
        self.root = root or []

    def _path(self, name: str) -> list[str]:
        return [*self.root, name]

    def string(self, prop: int) -> str | None:
        for kind, codec in ((_PT_UNICODE, "utf-16-le"), (_PT_STRING8, "cp1252")):
            path = self._path(f"{_SUBSTG}{prop:04X}{kind:04X}")
            if self.ole.exists("/".join(path)):
                raw = self.ole.openstream(path).read()
                return raw.decode(codec, errors="replace").rstrip("\x00") or None  # as stored: see _shown
        return None

    def binary(self, prop: int) -> bytes | None:
        path = self._path(f"{_SUBSTG}{prop:04X}{_PT_BINARY:04X}")
        if not self.ole.exists("/".join(path)):
            return None
        data: bytes = self.ole.openstream(path).read()
        return data

    def time(self, prop: int, header: int) -> str | None:
        """A PT_SYSTIME property from the fixed-length property stream, as ISO 8601 UTC."""
        path = self._path("__properties_version1.0")
        if not self.ole.exists("/".join(path)):
            return None
        data = self.ole.openstream(path).read()
        wanted = (prop << 16) | _PT_SYSTIME
        for at in range(header, len(data) - 15, 16):
            if int.from_bytes(data[at : at + 4], "little") == wanted:
                ticks = int.from_bytes(data[at + 8 : at + 16], "little")
                try:
                    when = _FILETIME_EPOCH + timedelta(microseconds=ticks // 10)
                except OverflowError:
                    return None
                return when.strftime("%Y-%m-%dT%H:%M:%SZ")
        return None

    def storages(self, prefix: str) -> list[list[str]]:
        depth = len(self.root) + 1
        seen: list[list[str]] = []
        for entry in self.ole.listdir(streams=False, storages=True):
            if len(entry) == depth and entry[: len(self.root)] == self.root and entry[-1].startswith(prefix):
                seen.append(entry)
        return sorted(seen)


def msg_headers(path: Path) -> tuple[dict[str, str | None], list[Attachment]]:
    try:
        ole = olefile.OleFileIO(str(path))
    except _READ_ERRORS as exc:
        raise ParseError(
            CORRUPT_FILE, f"the Outlook message cannot be opened ({type(exc).__name__})"
        ) from None
    with ole:
        msg = OutlookMessage(ole)
        try:
            transport = msg.string(0x007D)
            if transport:
                values = header_values(email.message_from_string(transport, policy=COMPAT))
            else:
                values = dict.fromkeys(HEADERS)
                for prop, column in _TAGS.items():
                    values[column] = _shown(msg.string(prop))
                name = _shown(msg.string(0x0C1A))
                address = _shown(msg.string(0x5D01) or msg.string(0x0C1F))
                values["from"] = f"{name} <{address}>" if name and address else (name or address)
                values["date"] = msg.time(0x0039, 32) or msg.time(0x0E06, 32)
            attachments = msg_attachments(msg)
        except _READ_ERRORS as exc:
            raise ParseError(
                CORRUPT_FILE, f"the Outlook message cannot be read ({type(exc).__name__})"
            ) from None
    return values, attachments


def msg_attachments(msg: OutlookMessage) -> list[Attachment]:
    found: list[Attachment] = []
    for storage in msg.storages("__attach_version1.0_#"):
        part = OutlookMessage(msg.ole, storage)
        name = _shown(part.string(0x3707) or part.string(0x3704) or part.string(0x3001))
        data = part.binary(0x3701)
        if data is None and msg.ole.exists("/".join([*storage, f"{_SUBSTG}3701000D"])):
            found.append(Attachment(name, None))  # an Outlook item inside an Outlook item
            continue
        mime = part.string(0x370E)
        found.append(Attachment(name, data or b"", _extension(mime) if mime else ""))
    return found


# ------------------------------------------------------------------------------------------------------- pst
def readpst_command(path: Path, out: Path) -> list[str] | None:
    """libpst's ``readpst`` (Debian ``pst-utils``), or ``None`` where it is not installed.

    ``-r`` one directory per folder, ``-b`` no RTF copies of bodies, ``-8`` UTF-8, ``-cv`` contacts as vCard, ``-q``
    quiet. Items Outlook keeps as deleted (``-D``) are left out: whoever deleted them meant them gone."""
    tool = shutil.which("readpst")
    return None if tool is None else [tool, "-q", "-r", "-b", "-8", "-cv", "-o", str(out), str(path)]


def _expand_pst(path: Path, w: _Writer) -> None:
    with tempfile.TemporaryDirectory(dir=path.parent, prefix="pst-") as tmp:
        out = Path(tmp)
        command = readpst_command(path, out)
        if command is None:
            raise ParseError(UNSUPPORTED_FORMAT, "this sandbox cannot read Outlook data files (no readpst)")
        try:
            done = subprocess.run(  # noqa: S603 - a fixed program and arguments; the file is a path
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=READPST_TIMEOUT_S,
                check=False,
                env=tool_env(),
            )
        except subprocess.TimeoutExpired:
            raise ParseError(CORRUPT_FILE, "the Outlook data file took too long to read") from None
        files = sorted(p for p in out.rglob("*") if p.is_file() and not p.is_symlink())
        if done.returncode != 0 and not files:
            raise ParseError(
                CORRUPT_FILE, f"the Outlook data file cannot be read (readpst {done.returncode})"
            )
        for file in files:
            w.entry()
            raw = file.relative_to(out).as_posix()
            name = clean_name(raw)
            if name is None:  # not reached: readpst writes below its output directory
                w.refuse(raw, UNSAFE_ARCHIVE_ENTRY)
            else:
                with file.open("rb") as fh:
                    w.extract(name, fh)
            file.unlink()  # the disk holds readpst's output once, not twice


# ---------------------------------------------------------------------------------------------- expansion
def expand_mail(path: Path, fmt: str, w: _Writer) -> None:
    """One level of an e-mail file: its attachments (or a PST's folders) as members."""
    if fmt == "pst":
        _expand_pst(path, w)
        return
    if fmt == "msg":
        _, attachments = msg_headers(path)
        _write(w, "", attachments)
        return
    try:
        if fmt == "eml":
            _write(w, "", mime_attachments(_eml(path)))
            return
        for number, msg in enumerate(mbox_messages(path), start=1):
            _write(w, f"message {number}/", mime_attachments(msg))
    except _READ_ERRORS as exc:
        raise ParseError(CORRUPT_FILE, f"the e-mail file cannot be read ({type(exc).__name__})") from None


# ------------------------------------------------------------------------------------------------- parser
def _row(values: dict[str, str | None], attachments: list[Attachment]) -> list[str | None]:
    names = [a.name or f"attachment {i}" for i, a in enumerate(attachments, start=1)]
    row = {**values, "attachments": str(len(attachments)), "attachment_names": "\n".join(names) or None}
    return [row.get(column) for column in COLUMNS]


@dataclass
class EmailParser:
    """The messages table of an ``.eml``, ``.msg`` or ``.mbox`` file (its attachments are expanded separately)."""

    name: str = MAIL_PARSER
    version: str = "1"
    formats: frozenset[str] = MESSAGE_FORMATS

    def detect(self, sniff: SniffResult) -> float:
        return 0.9 if sniff.format in self.formats else 0.0

    def parse(self, source: ParseSource) -> Iterator[ExtractedTable]:
        fmt, path = source.sniff.format, source.path
        meta = TableMeta.from_headers("messages", {"content": "messages"}, COLUMNS)

        def rows() -> Iterator[tuple[list[str | None], str]]:
            if fmt == "msg":
                values, attachments = msg_headers(path)
                yield _row(values, attachments), row_locator(message=1)
                return
            try:
                messages = [_eml(path)] if fmt == "eml" else mbox_messages(path)
                for number, msg in enumerate(messages, start=1):
                    names = mime_attachments(msg, content=False)
                    yield _row(header_values(msg), names), row_locator(message=number)
            except _READ_ERRORS as exc:
                raise ParseError(
                    CORRUPT_FILE, f"the e-mail file cannot be read ({type(exc).__name__})"
                ) from None

        batches = record_batches(meta.columns, rows())
        first = next(batches, None)
        if first is None:
            raise ParseError(NO_TABLES_FOUND, "the mailbox holds no messages")

        def again() -> Iterator[Any]:
            yield first
            yield from batches

        yield ExtractedTable(meta, again())


__all__ = ["MAIL_FORMATS", "MAIL_PARSER", "MESSAGE_FORMATS", "EmailParser", "expand_mail", "mime_attachments"]

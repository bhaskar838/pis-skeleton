"""dBase, FoxPro and Clipper tables (P1-T6a): one ``.dbf`` file is one table, ``data``, with its memo file if it came.

**Reading.** The header and field descriptors are read with dbfread's layouts (``DBFHeader``, ``DBFField``); the
records and memos are read here, in blocks and under limits, so a hostile header cannot make the field list, a record
or a memo unbounded (dbfread itself reads a dBase III memo to the end of the file, and quadratically). The field list
must end inside the header and fit the record size, or the file is ``CORRUPT_FILE``.

**Code page.** The language driver byte in the header names it (dbfread's table: ``0x01`` cp437, ``0x03``/``0x57``
cp1252, ``0xC9`` cp1251, …). A table that does not say (``0x00``, the usual case for Clipper and old dBase) is read
as UTF-8 if its text is valid UTF-8, otherwise in the code page the delimited parser's detection finds most likely in
a sample of its text (field names, character values and the start of text memos); a warning names it. Bytes the code
page cannot decode are replaced and counted.

**Records** come in file order with ``record=17`` locators: the record number dBase and FoxPro show (``RECNO()``),
deleted records counted, so a locator finds the same record there. Deleted records (marked ``*``, not yet packed) are
left out, with a count in the warnings; so are records with any other marker.

**Values** (plan D8: text as received, typed in Floor 2):

* character: decoded, the padding (trailing blanks and NULs) removed; a blank field is null;
* numeric and float: the digits as written, blanks removed (``  12.50`` → ``12.50``); an overflow (``*****``, a value
  too wide for its field) is null and counted;
* date: ISO ``2024-01-05``; a blank or zero date is null; anything else is kept as written and counted;
* logical: ``true``/``false``; ``?`` or blank is null;
* memo: the memo file's text, or ``base64:`` for pictures, OLE objects and binary memos;
* Visual FoxPro: integer and autoincrement as whole numbers, currency with its four decimals (``12.3400``), datetime
  as ISO 8601, double in the shortest exact form, varchar and varbinary at their stored length; the ``_NullFlags``
  column is hidden and its bits applied (each varchar/varbinary field has a "varlength" bit, and a nullable field's
  null bit follows it, as Microsoft's table-structure reference describes).

Declared types (``C(30)``, ``N(12,2)``, ``D``, ``M``) go to Bronze as metadata.

**Memo file.** A table and its memo file (``SALES.DBF`` with ``SALES.FPT`` or ``SALES.DBT``) arrive together only in
an archive: ``archives.py`` pairs them and the sandbox hands the memo over as ``ParseSource.memo``. Without it, memo
values are null and a warning says how many could not be read, and why.
"""

from __future__ import annotations

import base64
import datetime as dt
import re
import struct
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import BinaryIO

from dbfread.codepages import codepages
from dbfread.dbf import DBFField, DBFHeader

from parse_worker.contracts import CORRUPT_FILE, TOO_MANY_COLUMNS, UNSUPPORTED_FORMAT, SniffResult
from parse_worker.formats.base import (
    ExtractedTable,
    ParseError,
    ParseSource,
    TableMeta,
    as_text,
    record_batches,
)
from parse_worker.formats.delimited import detect_encoding

TABLE = "data"
HEADER_SIZE = 32
FIELD_SIZE = 32
TERMINATOR = 0x0D
MAX_COLUMNS = 16_384
CELLS_PER_BATCH = 2_000_000
MAX_BATCH_ROWS = 65_536
READ_BYTES = 4 * 1024 * 1024  # records are read in blocks of about this size
MEMO_LIMIT = 64 * 1024 * 1024  # one memo value; larger ones are counted as unreadable
SAMPLE_RECORDS = 10_000  # records whose text decides an undeclared code page
SAMPLE_BYTES = 1024 * 1024
SAMPLE_MEMO = 4096  # bytes of each text memo in that sample
_WORD_END = re.compile(rb"[\t\n\r ,.;:]")
JULIAN_ORDINAL = 1_721_425  # a Julian day number minus this is a proleptic Gregorian ordinal
DAY_MS = 86_400_000

LIVE, DELETED, END = 0x20, 0x2A, 0x1A
VISUAL_FOXPRO = frozenset({0x30, 0x31, 0x32})
DBASE_7 = frozenset({0x04, 0x8C})  # without and with a memo file
FOXPRO_MEMO = VISUAL_FOXPRO | {0xF5, 0xFB}  # tables whose memo file is an .fpt
SYSTEM, NULLABLE = 0x01, 0x02  # Visual FoxPro field flags
DB4_MEMO = b"\xff\xff\x08\x00"  # a dBase IV memo block starts with this, then its length
_FIXED = {"I": 4, "+": 4, "Y": 8, "T": 8, "@": 8, "O": 8, "D": 8, "L": 1}
_TRUE, _FALSE, _UNSET = frozenset(b"TtYy"), frozenset(b"FfNn"), frozenset(b"? \x00")
_PAIR = struct.Struct("<II")
_BE_PAIR = struct.Struct(">II")
_DOUBLE = struct.Struct("<d")


@dataclass
class Field:
    name: str
    type: str
    offset: int
    length: int
    decimals: int
    flags: int
    null_bit: int | None = None
    var_bit: int | None = None

    @property
    def hidden(self) -> bool:
        return self.type == "0" or bool(self.flags & SYSTEM)

    @property
    def declared(self) -> str:
        if self.type in "NF":
            return f"{self.type}({self.length},{self.decimals})"
        if self.type in "CVQ":
            return f"{self.type}({self.length})"
        return self.type


@dataclass
class Header:
    version: int
    records: int
    header_len: int
    record_len: int
    language_driver: int
    fields: list[Field]
    raw_names: list[bytes]  # field names as stored; decoded once the code page is known


def read_header(fh: BinaryIO, size: int) -> Header:
    head = fh.read(HEADER_SIZE)
    if len(head) < HEADER_SIZE:
        raise ParseError(CORRUPT_FILE, "the dBase header is cut short")
    h = DBFHeader.unpack(head)
    if h.dbversion in DBASE_7:  # 48-byte field descriptors and big-endian numbers: another layout altogether
        raise ParseError(UNSUPPORTED_FORMAT, "dBase 7 tables are not read yet")
    if h.headerlen <= HEADER_SIZE or h.headerlen > size or h.recordlen < 1:
        raise ParseError(CORRUPT_FILE, "the dBase header's sizes do not fit the file")
    descriptors = fh.read(h.headerlen - HEADER_SIZE)
    fields: list[Field] = []
    names: list[bytes] = []
    offset, pos = 1, 0
    while True:
        if pos >= len(descriptors):
            raise ParseError(CORRUPT_FILE, "the dBase field list does not end inside the header")
        if descriptors[pos] == TERMINATOR:
            break
        if pos + FIELD_SIZE > len(descriptors):
            raise ParseError(CORRUPT_FILE, "the dBase field list does not end inside the header")
        if len(fields) == MAX_COLUMNS:
            raise ParseError(TOO_MANY_COLUMNS, f"the table has more than {MAX_COLUMNS:,} columns")
        d = DBFField.unpack(descriptors[pos : pos + FIELD_SIZE])
        kind = chr(d.type[0])
        length, decimals = d.length, d.decimal_count
        if kind == "C":  # FoxPro and Clipper keep the high byte of a long character field's size here
            length, decimals = length | decimals << 8, 0
        # "B" is a double in Visual FoxPro (8 bytes) and a memo block number elsewhere (any size)
        double = kind == "B" and h.dbversion in VISUAL_FOXPRO
        if (kind in _FIXED and length != _FIXED[kind]) or (double and length != 8):
            raise ParseError(CORRUPT_FILE, "a dBase field has a size its type does not allow")
        names.append(d.name.split(b"\0", 1)[0])
        fields.append(Field("", kind, offset, length, decimals, d.reserved1 & 0xFF))
        offset += length
        pos += FIELD_SIZE
    if not fields:
        raise ParseError(CORRUPT_FILE, "the dBase table has no fields")
    if offset > h.recordlen:
        raise ParseError(CORRUPT_FILE, "the dBase fields do not fit the record size")
    header = Header(h.dbversion, h.numrecords, h.headerlen, h.recordlen, h.language_driver, fields, names)
    _assign_null_bits(header)
    return header


def _assign_null_bits(header: Header) -> None:
    """Visual FoxPro's ``_NullFlags`` bits, in field order: a varchar/varbinary field's "varlength" bit, then a
    nullable field's null bit. Bits count from the lowest bit of the first byte."""
    flags = next((f for f in header.fields if f.type == "0"), None)
    if flags is None:
        return
    bit = 0
    for f in header.fields:
        if f.type == "0":
            continue
        if f.type in "VQ":
            f.var_bit, bit = bit, bit + 1
        if f.flags & NULLABLE:
            f.null_bit, bit = bit, bit + 1
    if bit > flags.length * 8:
        raise ParseError(CORRUPT_FILE, "the table's null flags are too short for its nullable fields")


# ------------------------------------------------------------------------------------------------------ memos
class MemoFile:
    """Random access to a memo file: FoxPro ``.fpt`` (typed blocks), dBase III and dBase IV ``.dbt``."""

    def __init__(self, path: Path, version: int) -> None:
        self._fh = path.open("rb")
        self._size = path.stat().st_size
        head = self._fh.read(512)
        suffix = path.suffix.lower()
        self.foxpro = suffix == ".fpt" or (suffix != ".dbt" and version in FOXPRO_MEMO)
        if self.foxpro:
            block = int.from_bytes(head[6:8], "big") if len(head) >= 8 else 0
            self._block = block or 1  # SET BLOCKSIZE TO 0 means one-byte blocks
        else:
            block = int.from_bytes(head[20:22], "little") if len(head) >= 22 else 0
            self._block = block if version in (0x8B, 0x8E, 0xCB) and block >= 64 else 512

    def close(self) -> None:
        self._fh.close()

    def get(self, index: int) -> tuple[bytes, bool] | None:
        """The memo at block ``index`` and whether it is text, or ``None`` if it cannot be read."""
        start = index * self._block
        if start >= self._size:
            return None
        self._fh.seek(start)
        if self.foxpro:
            head = self._fh.read(_BE_PAIR.size)
            if len(head) < _BE_PAIR.size:
                return None
            kind, length = _BE_PAIR.unpack(head)
            if length > MEMO_LIMIT or start + _BE_PAIR.size + length > self._size:
                return None
            return self._fh.read(length), kind == 1
        head = self._fh.read(8)
        if head[:4] == DB4_MEMO:
            length = int.from_bytes(head[4:8], "little") - 8
            if not 0 <= length <= MEMO_LIMIT or start + 8 + length > self._size:
                return None
            return self._fh.read(length), True
        self._fh.seek(start)  # dBase III: text up to the first end-of-file mark
        data = bytearray()
        while len(data) <= MEMO_LIMIT:
            block = self._fh.read(512)
            end = block.find(b"\x1a")
            if end >= 0:
                data += block[:end]
                return bytes(data), True
            if not block:
                return bytes(data), True
            data += block
        return None


# ----------------------------------------------------------------------------------------------------- values
@dataclass
class Counts:
    replaced: int = 0  # text values with bytes the code page cannot decode
    overflow: int = 0  # numeric fields filled with *
    invalid: int = 0  # dates, logicals and datetimes that are not valid values
    memo_missing: int = 0  # memo values whose memo file did not come with the table
    memo_bad: int = 0  # memo pointers outside the memo file, or memos over the limit
    deleted: int = 0
    unreadable: int = 0  # records with a marker that is neither live nor deleted

    def warnings(self, encoding_note: str | None) -> list[str]:
        out = [encoding_note] if encoding_note else []
        if self.deleted:
            out.append(f"{self.deleted:,} deleted records were left out")
        if self.unreadable:
            out.append(f"{self.unreadable:,} records with an unknown marker were left out")
        if self.replaced:
            out.append(
                f"{self.replaced:,} text values had bytes the code page cannot show; they were replaced"
            )
        if self.overflow:
            out.append(
                f"{self.overflow:,} numbers were too wide for their field (shown as ***) and are empty"
            )
        if self.invalid:
            out.append(
                f"{self.invalid:,} dates, times or yes/no values are not valid; they are kept as written"
            )
        if self.memo_missing:
            out.append(
                f"{self.memo_missing:,} memo values are empty: the table's memo file (.fpt or .dbt) did not come with"
                " it. Upload the table and its memo file together in one zip archive"
            )
        if self.memo_bad:
            out.append(f"{self.memo_bad:,} memo values could not be read from the memo file and are empty")
        return out


Convert = Callable[[bytes, bytes], "str | None"]  # (record, null flags) -> Bronze text


def _integer(start: int, end: int) -> Convert:
    def convert(rec: bytes, _nf: bytes) -> str | None:
        return str(int.from_bytes(rec[start:end], "little", signed=True))

    return convert


def _currency(start: int, end: int) -> Convert:
    def convert(rec: bytes, _nf: bytes) -> str | None:  # ten-thousandths, as a signed 64-bit integer
        return format(Decimal(int.from_bytes(rec[start:end], "little", signed=True)).scaleb(-4), "f")

    return convert


def _double(start: int, end: int) -> Convert:
    def convert(rec: bytes, _nf: bytes) -> str | None:
        return as_text(_DOUBLE.unpack(rec[start:end])[0])

    return convert


def _raw(start: int, end: int) -> Convert:
    def convert(rec: bytes, _nf: bytes) -> str | None:
        return "base64:" + base64.b64encode(rec[start:end]).decode("ascii")

    return convert


class Values:
    """Per-field converters from a record's bytes to Bronze text."""

    def __init__(self, header: Header, encoding: str, memo: MemoFile | None, counts: Counts) -> None:
        self.header = header
        self.encoding = encoding
        self.memo = memo
        self.counts = counts
        self.flags = next((f for f in header.fields if f.type == "0"), None)

    def text(self, raw: bytes) -> str:
        try:
            return raw.decode(self.encoding)
        except UnicodeDecodeError:
            self.counts.replaced += 1
            return raw.decode(self.encoding, "replace")

    def converter(self, f: Field) -> Convert:
        start, end = f.offset, f.offset + f.length
        kind = f.type
        visual = self.header.version in VISUAL_FOXPRO
        if kind in "VQ":
            base = self._var(f, kind == "V")
        elif kind == "C":
            base = self._char(start, end)
        elif kind in "NF":
            base = self._number(start, end)
        elif kind == "D":
            base = self._date(start, end)
        elif kind == "L":
            base = self._logical(start)
        elif kind in "I+":
            base = _integer(start, end)
        elif kind == "Y":
            base = _currency(start, end)
        elif kind in "T@":
            base = self._datetime(start, end)
        elif kind == "O" or (kind == "B" and visual):
            base = _double(start, end)
        elif kind in "MGPWB":
            base = self._memo(start, end, text=kind == "M")
        else:  # a type no reader documents: its bytes, losslessly
            base = _raw(start, end)
        if f.null_bit is None or self.flags is None:
            return base
        return self._nullable(f.null_bit, base)

    def _nullable(self, bit: int, base: Convert) -> Convert:
        byte, mask = bit >> 3, 1 << (bit & 7)

        def convert(rec: bytes, nf: bytes) -> str | None:
            return None if nf[byte] & mask else base(rec, nf)

        return convert

    def _char(self, start: int, end: int) -> Convert:
        def convert(rec: bytes, _nf: bytes) -> str | None:
            raw = rec[start:end].rstrip(b" \x00")
            return self.text(raw) if raw else None

        return convert

    def _var(self, f: Field, text: bool) -> Convert:
        start, end, bit = f.offset, f.offset + f.length, f.var_bit
        byte, mask = (bit >> 3, 1 << (bit & 7)) if bit is not None else (0, 0)

        def convert(rec: bytes, nf: bytes) -> str | None:
            raw = rec[start:end]
            if bit is not None and nf[byte] & mask:
                raw = raw[
                    : min(raw[-1], len(raw) - 1)
                ]  # shorter than the field: the last byte holds the length
            elif bit is None:
                raw = raw.rstrip(b" \x00")
            if text:
                return self.text(raw)
            return as_text(raw)

        return convert

    def _number(self, start: int, end: int) -> Convert:
        def convert(rec: bytes, _nf: bytes) -> str | None:
            raw = rec[start:end].strip(b" \x00")
            if not raw:
                return None
            if not raw.strip(b"*"):
                self.counts.overflow += 1
                return None
            return raw.decode("latin-1")

        return convert

    def _date(self, start: int, end: int) -> Convert:
        def convert(rec: bytes, _nf: bytes) -> str | None:
            raw = rec[start:end]
            if not raw.strip(b" 0\x00"):
                return None
            try:
                return dt.date(int(raw[:4]), int(raw[4:6]), int(raw[6:8])).isoformat()
            except ValueError:
                self.counts.invalid += 1
                return raw.strip(b" \x00").decode("latin-1")

        return convert

    def _logical(self, start: int) -> Convert:
        def convert(rec: bytes, _nf: bytes) -> str | None:
            c = rec[start]
            if c in _TRUE:
                return "true"
            if c in _FALSE:
                return "false"
            if c in _UNSET:
                return None
            self.counts.invalid += 1
            return chr(c)

        return convert

    def _datetime(self, start: int, end: int) -> Convert:
        def convert(rec: bytes, _nf: bytes) -> str | None:
            raw = rec[start:end]
            if not raw.strip(b" \x00"):
                return None
            day, ms = _PAIR.unpack(raw)
            if day == 0:
                return None
            try:
                if ms >= DAY_MS:
                    raise ValueError("milliseconds past the end of the day")
                value = dt.datetime.combine(dt.date.fromordinal(day - JULIAN_ORDINAL), dt.time())
            except (ValueError, OverflowError):
                self.counts.invalid += 1
                return None
            value += dt.timedelta(milliseconds=ms)
            return value.isoformat(timespec="milliseconds" if ms % 1000 else "seconds")

        return convert

    def _memo(self, start: int, end: int, *, text: bool) -> Convert:
        width = end - start

        def convert(rec: bytes, _nf: bytes) -> str | None:
            index = memo_index(rec[start:end], width)
            if index is None:
                self.counts.memo_bad += 1
                return None
            if index == 0:
                return None
            if self.memo is None:
                self.counts.memo_missing += 1
                return None
            found = self.memo.get(index)
            if found is None:
                self.counts.memo_bad += 1
                return None
            data, is_text = found
            return self.text(data) if text and is_text else as_text(data)

        return convert


# ----------------------------------------------------------------------------------------------------- records
def records(fh: BinaryIO, header: Header, counts: Counts | None = None) -> Iterator[tuple[int, bytes]]:
    """``(record number, record bytes)`` of live records, in file order. Deleted ones are counted in ``counts``."""
    size = header.record_len
    per_read = max(1, READ_BYTES // size)
    fh.seek(header.header_len)
    recno = 0
    while True:
        block = fh.read(size * per_read)
        if not block:
            return
        for start in range(0, len(block), size):
            if header.records and recno >= header.records:
                return
            rec = block[start : start + size]
            if len(rec) < size or rec[0] == END:
                return
            recno += 1
            if rec[0] == DELETED:
                if counts is not None:
                    counts.deleted += 1
            elif rec[0] != LIVE:
                if counts is not None:
                    counts.unreadable += 1
            else:
                yield recno, rec


def memo_index(raw: bytes, width: int) -> int | None:
    """A memo field's block number (0: no memo), or ``None`` if it is not a number. Visual FoxPro stores it as a
    4-byte integer, older formats as ten digits."""
    if width == 4:
        return int.from_bytes(raw, "little")
    digits = raw.strip(b" \x00")
    if not digits:
        return 0
    return int(digits) if digits.isdigit() else None


def _memo_sample(text: bytes) -> bytes:
    """The start of a text memo for code-page detection, never ending in half a character: cut where a word ends
    (white space and these punctuation marks are never part of a multi-byte character in any code page detection
    chooses from), or, with none in reach, before a UTF-8 sequence the cut may have split."""
    if len(text) <= SAMPLE_MEMO:
        return text
    head = text[:SAMPLE_MEMO]
    ends = [m.end() for m in _WORD_END.finditer(head)]
    if ends:
        return head[: ends[-1]]
    lead = max(head.rfind(bytes([b])) for b in range(0xC0, 0x100))
    return head[:lead] if lead >= len(head) - 4 else head


def choose_encoding(fh: BinaryIO, header: Header, memo: MemoFile | None = None) -> tuple[str, str | None]:
    """The code page the header declares, or one detected from a sample of the character fields and text memos."""
    declared = codepages.get(header.language_driver) if header.language_driver else None
    if declared is not None:
        return declared[0], None
    text_fields = [f for f in header.fields if f.type in "CV" and not f.hidden]
    memo_fields = [f for f in header.fields if f.type == "M"] if memo is not None else []
    # Whole values, one per line: the sample is complete text, never a character cut in half.
    sample = bytearray(b"".join(name + b"\n" for name in header.raw_names))
    for n, (_, rec) in enumerate(records(fh, header)):
        if n == SAMPLE_RECORDS or len(sample) >= SAMPLE_BYTES:
            break
        for f in text_fields:
            value = rec[f.offset : f.offset + f.length].rstrip(b" \x00")
            if value:
                sample += value + b"\n"
        for f in memo_fields:
            index = memo_index(rec[f.offset : f.offset + f.length], f.length)
            found = memo.get(index) if memo is not None and index else None
            if found is not None and found[1]:
                sample += _memo_sample(found[0]) + b"\n"
    encoding = detect_encoding(bytes(sample))
    if bytes(sample).isascii():
        return encoding, None
    return encoding, f"the table does not declare its code page; its text was read as {encoding}"


@dataclass
class DbfParser:
    name: str = "dbf"
    version: str = "1"
    formats: frozenset[str] = frozenset({"dbf"})

    def detect(self, sniff: SniffResult) -> float:
        return 0.9 if sniff.format == "dbf" else 0.0

    def parse(self, source: ParseSource) -> Iterator[ExtractedTable]:
        size = source.path.stat().st_size
        with source.path.open("rb") as fh:
            header = read_header(fh, size)
            memo = MemoFile(source.memo, header.version) if source.memo is not None else None
            try:
                encoding, note = choose_encoding(fh, header, memo)
                visible = [f for f in header.fields if not f.hidden]
                headers: list[str | None] = []
                for f, raw in zip(header.fields, header.raw_names, strict=True):
                    f.name = raw.decode(encoding, "replace").strip()
                    if not f.hidden:
                        headers.append(f.name)
                meta = TableMeta.from_headers(TABLE, {}, headers, [], [f.declared for f in visible])
                counts = Counts()
                values = Values(header, encoding, memo, counts)
                converters = [values.converter(f) for f in visible]
                flags = values.flags
                nf_start = flags.offset if flags is not None else 0
                nf_end = nf_start + flags.length if flags is not None else 0

                def rows() -> Iterator[tuple[list[str | None], str]]:
                    for recno, rec in records(fh, header, counts):
                        nf = rec[nf_start:nf_end]
                        yield [c(rec, nf) for c in converters], f"record={recno}"
                    meta.warnings.extend(counts.warnings(note))

                batch_rows = max(1, min(MAX_BATCH_ROWS, CELLS_PER_BATCH // max(1, len(visible))))
                yield ExtractedTable(meta, record_batches(meta.columns, rows(), batch_rows=batch_rows))
            finally:
                if memo is not None:
                    memo.close()

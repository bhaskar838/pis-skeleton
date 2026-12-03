"""Delimited text (P1-T4a, SPEC §5.7): ``.csv`` ``.tsv`` ``.psv`` ``.txt`` → one table, plus its quarantine.

Every decision comes from the start of the file (the *sample*, 1 MiB) and the first records; the file is then read
once, streaming.

1. **Encoding.** The sniff's hint (byte-order mark, UTF-16 byte pattern) wins. Otherwise UTF-8 if the sample is
   valid UTF-8; otherwise charset-normalizer, limited to the code pages business exports use (``CANDIDATES``). Short
   samples often fit several code pages equally well: then the reading with the fewest symbols glued to words wins
   (``£ódŸ`` is Polish read as Windows-1252), and on a tie the more common code page (``CANDIDATES`` order). Bytes
   further on that the chosen codec cannot decode become U+FFFD and are counted in a warning.
2. **Dialect.** Every candidate delimiter (``,`` ``;`` tab ``|``) and quote (``"`` ``'``) parses the sample; the one
   giving the largest share of records with the same field count (more than one field) wins. Ties go to the
   extension's delimiter, then to the order above.
3. **Layout.** Leading records with fewer than half their fields filled (titles, "generated on" notes) are a
   preamble. The next record is the header when its cells read differently from the values below them (text above
   numbers, dates, codes or e-mail addresses); a number above numbers counts against. Text above text says nothing,
   and with no evidence either way the record is a header unless it holds values, as most exports have one. Without
   a header the columns are numbered (``column_1``, …), the first record stays data, and a warning says so.
4. **Ragged rows** (field count differs from the table's width): empty fields past the width are dropped
   (spreadsheet exports add them); short rows are padded with nulls and counted in a warning; rows that still have
   too many fields cannot be placed and go to the quarantine table, as do preamble records (SPEC P12: nothing is
   dropped silently). Blank lines and records whose fields are all empty hold no values: skipped and counted.

Values stay exactly as received (plan D8): nothing is trimmed and ``""`` stays ``""``; only padding is null. A row's
locator is the line its record starts on (``line=17``; a quoted field can span lines).

The quarantine table (``quarantined rows``) has ``reason`` (``preamble`` or ``too_many_fields``), ``field_count``
and ``fields`` (the record's fields as a JSON array). Its rows are spooled to a temporary file next to the input
while the main table streams, so memory stays flat however many rows are quarantined.
"""

from __future__ import annotations

import codecs
import csv
import io
import itertools
import json
import math
import re
import tempfile
import threading
import unicodedata
from collections import Counter
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from typing import IO, TYPE_CHECKING

from charset_normalizer import from_bytes

if TYPE_CHECKING:
    import _csv

from parse_worker.contracts import CORRUPT_FILE, TOO_MANY_COLUMNS, UNKNOWN_ENCODING, SniffResult
from parse_worker.formats.base import (
    BATCH_ROWS,
    ExtractedTable,
    LocatorValue,
    ParseError,
    ParseSource,
    TableMeta,
    record_batches,
    row_locator,
)

TABLE = "data"
QUARANTINE = "quarantined rows"
QUARANTINE_HEADERS = ("reason", "field_count", "fields")
PREAMBLE, TOO_MANY_FIELDS = "preamble", "too_many_fields"

SAMPLE_BYTES = 1024 * 1024
SAMPLE_ROWS = 200  # records the dialect and the layout are decided on
PREAMBLE_ROWS = 20  # how far down the header may start
FIELD_LIMIT = 8 * 1024 * 1024  # characters in one field: an unbalanced quote must not swallow the whole file
MAX_COLUMNS = 16_384  # Excel's limit; wider "tables" are broken files
CELLS_PER_BATCH = 2_000_000  # keeps a record batch's size bounded for wide tables
DELIMITERS = (",", ";", "\t", "|")
QUOTES = ('"', "'")
EXTENSION_DELIMITER = {".csv": ",", ".tsv": "\t", ".tab": "\t", ".psv": "|"}
EXTENSION_SCORE: dict[str | None, float] = {
    ".csv": 0.9,
    ".tsv": 0.9,
    ".tab": 0.9,
    ".psv": 0.9,
    ".txt": 0.6,
    ".dat": 0.4,  # fixed-width files with a copybook (P1-T7) will claim these with a higher score
    None: 0.5,
}
# Code pages charset-normalizer may choose from, most common first (the tie-break order). Exotic code pages it would
# otherwise consider (mac-latin2, cp775, …) fit short Western samples as well as the right one and are never meant.
CANDIDATES = (
    "cp1252",
    "iso8859_15",
    "latin_1",
    "cp1250",
    "iso8859_2",
    "cp1251",
    "koi8_r",
    "koi8_u",
    "cp866",
    "cp1253",
    "cp1254",
    "cp1255",
    "cp1256",
    "cp1257",
    "cp1258",
    "cp874",
    "cp932",
    "shift_jis",
    "euc_jp",
    "gb18030",
    "big5",
    "cp949",
    "euc_kr",
    "cp437",
    "cp850",
    "mac_roman",
)
MULTI_BYTE = frozenset({"cp932", "shift_jis", "euc_jp", "gb18030", "big5", "cp949", "euc_kr"})
CHAOS_TIE = 0.02  # charset-normalizer "mess" scores this close are a tie
_BOM = "\ufeff"


# --------------------------------------------------------------------------------------------------- encoding
_ERRORS = "dcs-delimited-replace"
_undecodable = threading.local()


def _replace_and_count(exc: UnicodeError) -> tuple[str, int]:
    if not isinstance(exc, UnicodeDecodeError):
        raise exc
    _undecodable.count = getattr(_undecodable, "count", 0) + (exc.end - exc.start)
    return "\ufffd", exc.end


codecs.register_error(_ERRORS, _replace_and_count)

_NON_ASCII = re.compile(r"[^\x00-\x7f]")


_EAST_ASIAN = frozenset({"CJK", "HIRAGANA", "KATAKANA", "HANGUL", "HALFWIDTH", "FULLWIDTH", "IDEOGRAPHIC"})


def _script(char: str) -> str:
    """The script a letter belongs to (``LATIN``, ``CYRILLIC``, …); Chinese, Japanese and Korean count as one."""
    word = unicodedata.name(char, "?").split(" ", 1)[0]
    return "EAST ASIAN" if word in _EAST_ASIAN else word


def oddness(text: str) -> int:
    """How implausible a decoding looks: control characters, symbols glued to words (``¯ó³ta``), capitals inside
    words (``dŸ``), letters of unrelated scripts glued together (a CJK character between Latin letters). Only
    non-ASCII characters and their neighbours are looked at: every candidate decodes ASCII the same way."""
    odd = 0
    for match in _NON_ASCII.finditer(text):
        i = match.start()
        char = text[i]
        category = unicodedata.category(char)
        before = text[i - 1] if i else " "
        after = text[i + 1] if i + 1 < len(text) else " "
        if category[0] == "C":
            odd += 2
            continue
        glued_symbol = (category[0] == "S" or category == "No") and (before.isalpha() or after.isalpha())
        inner_capital = category == "Lu" and before.isalpha() and before.islower()
        odd += glued_symbol or inner_capital
        if char.isalpha():
            script = _script(char)
            odd += (
                before.isalpha() and _script(before) != script
            )  # a non-ASCII neighbour is compared from its side
            odd += after.isascii() and after.isalpha() and _script(after) != script
    return odd


def detect_encoding(sample: bytes, hint: str | None = None, *, complete: bool = True) -> str:
    """The codec to read the file with (a Python codec name). ``complete`` says whether ``sample`` is the file."""
    if hint:
        return codecs.lookup(hint).name
    try:
        codecs.getincrementaldecoder("utf-8")().decode(sample, final=complete)
    except UnicodeDecodeError:
        pass
    else:
        return "utf-8"
    if not complete:  # whole lines only, so the last character is not cut in half
        sample = sample[: sample.rfind(b"\n") + 1] or sample
    matches = list(from_bytes(sample, cp_isolation=list(CANDIDATES)))
    if not matches:
        raise ParseError(UNKNOWN_ENCODING, "no supported text encoding fits the start of the file")
    best = min(m.chaos for m in matches)
    names = {
        name
        for m in matches
        if m.chaos <= best + CHAOS_TIE
        for name in [m.encoding, *m.could_be_from_charset]
        if name in CANDIDATES
    }
    # A clean multi-byte decoding is much stronger evidence than a single-byte one (Korean also decodes as Thai).
    return min(
        names, key=lambda n: (oddness(sample.decode(n, "replace")), n not in MULTI_BYTE, CANDIDATES.index(n))
    )


# ---------------------------------------------------------------------------------------------------- dialect
@dataclass(frozen=True)
class Dialect:
    delimiter: str
    quote: str


def _reader(lines: Iterable[str], dialect: Dialect) -> _csv.Reader:
    return csv.reader(
        lines, delimiter=dialect.delimiter, quotechar=dialect.quote, doublequote=True, strict=False
    )


def _filled(row: Sequence[str]) -> int:
    return sum(1 for f in row if f.strip())


def _sample_records(text: str, dialect: Dialect) -> list[list[str]]:
    rows: list[list[str]] = []
    try:
        for row in _reader(io.StringIO(text, newline=""), dialect):
            if row:  # blank lines say nothing; ",,," does (three empty fields)
                rows.append(row)
                if len(rows) == SAMPLE_ROWS:
                    break
    except csv.Error:
        pass  # what parsed before the error still counts; the real pass reports the error
    return rows


def _modal_width(rows: Sequence[Sequence[str]]) -> tuple[int, int]:
    """The most common field count (the larger one on a tie) and how many rows have it."""
    widths = Counter(len(r) for r in rows)
    width, count = max(widths.items(), key=lambda kv: (kv[1], kv[0]))
    return width, count


def sniff_dialect(text: str, extension: str | None = None) -> Dialect:
    """A dialect that splits at least half the records into several fields beats one that does not (a title and a
    few ragged rows must not make "one field per row" look consistent); then the share of records with the most
    common field count decides. A single column whose values sometimes hold a comma stays a single column."""
    preferred = EXTENSION_DELIMITER.get(extension or "", ",")
    best, best_key = Dialect(preferred, '"'), (False, 0.0, False, 0, 0)
    for qi, quote in enumerate(QUOTES):
        for di, delimiter in enumerate(DELIMITERS):
            dialect = Dialect(delimiter, quote)
            rows = _sample_records(text, dialect)
            if not rows:
                continue
            multi = [r for r in rows if len(r) > 1]
            split = 2 * len(multi) >= len(rows)
            _, count = _modal_width(multi if split else rows)
            key = (split, round(count / len(rows), 4), delimiter == preferred, -qi, -di)
            if key > best_key:
                best, best_key = dialect, key
    return best


# ----------------------------------------------------------------------------------------------------- layout
_NUMBER = re.compile(r"^[-+(]?\s*[$€£₹¥]?\s*(\d[\d,.' ]*|\.\d+)(e[-+]?\d+)?\s*\)?\s*%?$", re.I)
_TIME = r"\d{1,2}:\d{2}(:\d{2}(\.\d+)?)?\s*(am|pm|z|[-+]\d{2}:?\d{2})?"
_DAY = r"\d{1,4}[-/.](\d{1,2}|[a-z]{3,9})[-/.]\d{1,4}"  # 2024-01-31, 31/01/2024, 31-Jan-2024
_WORDY = r"[a-z]{3,9}\.? \d{1,2},? \d{4}|\d{1,2} [a-z]{3,9},? \d{2,4}"  # Jan 31, 2024; 31 Jan 2024
_DATE = re.compile(rf"^(({_DAY}|{_WORDY})([ t]{_TIME})?|{_TIME})$", re.I)
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_YEAR = re.compile(r"^(19|20)\d{2}$")
_BOOL = frozenset({"true", "false", "yes", "no", "y", "n"})
_VALUE_KINDS = frozenset({"number", "year", "date", "email", "bool"})


def cell_kind(cell: str) -> str:
    """``empty`` | ``bool`` | ``year`` | ``number`` | ``date`` | ``email`` | ``code`` (letters and digits) | ``text``.

    Years are their own kind: ``Region,2024,2025`` above amounts is a header, ``2024`` above ``2025`` is data."""
    s = cell.strip()
    if not s:
        return "empty"
    if s.lower() in _BOOL:
        return "bool"
    if _YEAR.match(s):
        return "year"
    if _NUMBER.match(s):
        return "number"
    if _DATE.match(s):
        return "date"
    if _EMAIL.match(s):
        return "email"
    if any(c.isdigit() for c in s):
        return "code"
    return "text"


def looks_like_header(first: Sequence[str], rest: Sequence[Sequence[str]]) -> bool:
    kinds = [cell_kind(c) for c in first]
    if all(k == "empty" for k in kinds):
        return False
    votes = 0
    for j, kind in enumerate(kinds):
        if kind == "empty":
            continue
        column = [k for k in (cell_kind(r[j]) for r in rest if j < len(r)) if k != "empty"]
        if not column:
            continue
        dominant, count = Counter(column).most_common(1)[0]
        if count < 0.6 * len(column):
            continue  # a mixed column says nothing
        if kind != dominant:
            votes += 1
        elif dominant != "text":
            votes -= 1  # a number above numbers, a date above dates: data
    if votes:
        return votes > 0
    return not any(k in _VALUE_KINDS for k in kinds)


def _trimmed(row: Sequence[str]) -> list[str]:
    end = len(row)
    while end and not row[end - 1].strip():
        end -= 1
    return list(row[:end])


@dataclass(frozen=True)
class Layout:
    start: int  # index of the header, or of the first data record, among the records looked at
    header: bool
    width: int


def detect_layout(rows: Sequence[Sequence[str]]) -> Layout:
    multi = [r for r in rows if len(r) > 1]
    modal, _ = _modal_width(multi if 2 * len(multi) >= len(rows) else rows)
    need = 1 if modal < 2 else max(2, math.ceil(modal / 2))
    start = next((i for i, row in enumerate(rows[:PREAMBLE_ROWS]) if _filled(row) >= need), 0)
    header = looks_like_header(rows[start], rows[start + 1 :])
    width = max(modal, len(_trimmed(rows[start]))) if header else modal
    return Layout(start, header, width)


# ----------------------------------------------------------------------------------------------------- parser
Record = tuple[int, list[str]]


def _records(stream: IO[str], dialect: Dialect, field_limit: int) -> Iterator[Record]:
    """``(first line, fields)`` for every record, blank lines included (as empty lists)."""
    lines = iter(stream)
    first = next(lines, "").removeprefix(
        _BOM
    )  # before the reader: a quoted first cell must start with its quote
    reader = _reader(itertools.chain([first], lines), dialect)
    end = 0
    try:
        for row in reader:
            start, end = end + 1, reader.line_num
            yield start, row
    except csv.Error as exc:
        if "field limit" in str(exc):
            detail = f"a field longer than {field_limit} characters (unbalanced quote?) from line {end + 1}"
        else:
            detail = f"unreadable delimited text near line {end + 1}"
        raise ParseError(CORRUPT_FILE, detail) from None


@dataclass
class _Counts:
    skipped: int = 0
    padded: int = 0
    too_wide: int = 0
    quarantined: int = 0
    done: bool = False


def _fit(row: list[str], width: int) -> list[str | None] | None:
    """The row at the table's width, or None if values would be lost."""
    if len(row) > width:
        if any(f.strip() for f in row[width:]):
            return None
        return list(row[:width])
    if len(row) < width:
        return [*row, *([None] * (width - len(row)))]
    return list(row)


_MOVED = "moved to the quarantine table"


def _count(n: int, noun: str) -> str:
    return f"{n} {noun}{'' if n == 1 else 's'}"


@dataclass
class DelimitedParser:
    name: str = "delimited"
    version: str = "1"
    formats: frozenset[str] = frozenset({"text"})
    sample_bytes: int = SAMPLE_BYTES
    field_limit: int = FIELD_LIMIT
    max_columns: int = MAX_COLUMNS

    def detect(self, sniff: SniffResult) -> float:
        if sniff.format not in self.formats:
            return 0.0
        return EXTENSION_SCORE.get(sniff.extension, 0.0)

    def parse(self, source: ParseSource) -> Iterator[ExtractedTable]:
        csv.field_size_limit(self.field_limit)  # process-wide; the sandbox runs one job per process
        with source.path.open("rb") as fh:
            sample = fh.read(self.sample_bytes)
        complete = len(sample) < self.sample_bytes
        encoding = detect_encoding(sample, source.sniff.encoding, complete=complete)
        text = sample.decode(encoding, "replace").removeprefix(_BOM)
        if not complete:
            text = text[: text.rfind("\n") + 1] or text
        dialect = sniff_dialect(text, source.sniff.extension)

        with (
            source.path.open("rb") as raw,
            io.TextIOWrapper(raw, encoding=encoding, errors=_ERRORS, newline="") as stream,
            tempfile.TemporaryFile("w+", encoding="utf-8", dir=source.path.parent) as spill,
        ):
            _undecodable.count = 0
            counts = _Counts()
            records = _records(stream, dialect, self.field_limit)
            head: list[Record] = []
            for line, row in records:
                if _filled(row):
                    head.append((line, row))
                    if len(head) == SAMPLE_ROWS:
                        break
                else:
                    counts.skipped += 1
            if not head:
                return  # nothing but blank lines: no table (the sandbox reports NO_TABLES_FOUND)

            layout = detect_layout([row for _, row in head])
            width = layout.width
            if width > self.max_columns:
                raise ParseError(
                    TOO_MANY_COLUMNS, f"{width} columns; at most {self.max_columns} are supported"
                )

            def quarantine(line: int, reason: str, row: list[str]) -> None:
                spill.write(json.dumps([line, reason, row], ensure_ascii=False) + "\n")
                counts.quarantined += 1

            warnings: list[str] = []
            for line, row in head[: layout.start]:
                quarantine(line, PREAMBLE, row)
            if layout.start:
                warnings.append(f"{_count(layout.start, 'row')} before the table {_MOVED}")
            start_line, first = head[layout.start]
            locator: dict[str, LocatorValue] = {
                "encoding": encoding,
                "delimiter": dialect.delimiter,
                "quote": dialect.quote,
            }
            if layout.header:
                locator["header_line"] = start_line
                cells = first[:width]
                headers: list[str | None] = [c if c.strip() else None for c in cells]
                headers += [None] * (width - len(headers))
                body = head[layout.start + 1 :]
            else:
                locator["first_line"] = start_line
                headers = [None] * width
                body = head[layout.start :]
                warnings.append("no header row found; columns are numbered")
            meta = TableMeta.from_headers(TABLE, locator, headers, warnings)

            def rows() -> Iterator[tuple[Sequence[str | None], str]]:
                for line, row in itertools.chain(body, records):
                    if not _filled(row):
                        counts.skipped += 1
                        continue
                    values = _fit(row, width)
                    if values is None:
                        quarantine(line, TOO_MANY_FIELDS, row)
                        counts.too_wide += 1
                        continue
                    if len(row) < width:
                        counts.padded += 1
                    yield values, row_locator(line=line)
                # The Bronze writer reads a table's warnings after its last batch, so these counts reach it.
                if counts.skipped:
                    meta.warnings.append(f"{_count(counts.skipped, 'blank or empty row')} skipped")
                if counts.padded:
                    meta.warnings.append(f"{_count(counts.padded, 'short row')} padded with empty cells")
                if counts.too_wide:
                    meta.warnings.append(
                        f"{_count(counts.too_wide, 'row')} with more fields than columns {_MOVED}"
                    )
                undecodable = getattr(_undecodable, "count", 0)
                if undecodable:
                    meta.warnings.append(
                        f"{_count(undecodable, 'undecodable byte')} replaced with U+FFFD (not valid {encoding})"
                    )
                counts.done = True

            batch_rows = max(1, min(BATCH_ROWS, CELLS_PER_BATCH // max(1, width)))
            yield ExtractedTable(meta, record_batches(meta.columns, rows(), batch_rows=batch_rows))

            if not counts.done:
                raise RuntimeError("the table's batches must be consumed before the next table is asked for")
            if counts.quarantined:
                spill.seek(0)
                qlocator: dict[str, LocatorValue] = {**locator, "quarantine_of": TABLE}
                qlocator.pop("header_line", None)
                qlocator.pop("first_line", None)
                qmeta = TableMeta.from_headers(QUARANTINE, qlocator, QUARANTINE_HEADERS)
                yield ExtractedTable(qmeta, record_batches(qmeta.columns, _spilled(spill)))


def _spilled(spill: IO[str]) -> Iterator[tuple[Sequence[str | None], str]]:
    for text in spill:
        line, reason, fields = json.loads(text)
        yield [reason, str(len(fields)), json.dumps(fields, ensure_ascii=False)], row_locator(line=line)

"""Delimited text (P1-T4a, SPEC §5.7): ``.csv`` ``.tsv`` ``.psv`` ``.txt`` → one table, plus its quarantine.
Text named like a spreadsheet (``.xls``, ``.xlsx``, …: portal exports) is read too, with a warning.

Every decision comes from the start of the file (the *sample*, 1 MiB) and the first records; the file is then read
once, streaming.

1. **Encoding.** The sniff's hint (byte-order mark, UTF-16 byte pattern) wins. Otherwise UTF-8 if the sample is
   valid UTF-8; otherwise charset-normalizer, limited to the code pages business exports use (``CANDIDATES``). Short
   samples often fit several code pages equally well: then the reading with the fewest symbols glued to words wins
   (``£ódŸ`` is Polish read as Windows-1252), and on a tie the more common code page (``CANDIDATES`` order). A file
   mixing UTF-8 lines with lines in a single-byte code page is read with both (``mixedtext``), with a warning. Bytes
   further on that the chosen codec cannot decode become U+FFFD and are counted in a warning.
2. **Dialect.** Every candidate delimiter (``,`` ``;`` tab ``|``) and quote (``"`` ``'``) parses the sample; the one
   giving the largest share of records with the same field count (more than one field) wins. Ties go to the
   extension's delimiter, then to the order above.
3. **Layout.** Leading records with fewer than half their fields filled (titles, "generated on" notes) are a
   preamble, and so is a shorter record (a report's ``Page,1``) right above a full-width record that is clearly a
   header. The next record is the header when its cells read differently from the values below them (text above
   numbers, dates, codes or e-mail addresses); a number above numbers counts against. Text above text says nothing,
   and with no evidence either way the record is a header unless it holds values, as most exports have one. Without
   a header the columns are numbered (``column_1``, …), the first record stays data, and a warning says so. A paged
   report repeats its header and its page lines further down: records equal to the header, and short records
   starting like a preamble record, go to the quarantine table (``repeated_header``, ``preamble``).
4. **Ragged rows** (field count differs from the table's width): empty fields past the width are dropped
   (spreadsheet exports add them); short rows are padded with nulls and counted in a warning; rows that still have
   too many fields cannot be placed and go to the quarantine table, as do preamble records (SPEC P12: nothing is
   dropped silently). Blank lines and records whose fields are all empty hold no values: skipped and counted.

Values stay exactly as received (plan D8): nothing is trimmed and ``""`` stays ``""``; only padding is null. A row's
locator is the line its record starts on (``line=17``; a quoted field can span lines).

The quarantine table (``quarantined rows``) has ``reason`` (``preamble``, ``repeated_header`` or
``too_many_fields``), ``field_count`` and ``fields`` (the record's fields as a JSON array). Its rows are spooled to a
temporary file next to the input while the main table streams, so memory stays flat however many rows are
quarantined.
"""

from __future__ import annotations

import codecs
import csv
import io
import itertools
import json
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
from parse_worker.formats.layout import PREAMBLE_ROWS, cell_kind, header_votes, is_header, needed_filled
from parse_worker.formats.mixedtext import (
    fallback_warning,
    mixed_name,
    reset_fallback,
    utf8_characters,
    utf8_shape,
    without_utf8,
)

TABLE = "data"
QUARANTINE = "quarantined rows"
QUARANTINE_HEADERS = ("reason", "field_count", "fields")
PREAMBLE, TOO_MANY_FIELDS, REPEATED_HEADER = "preamble", "too_many_fields", "repeated_header"

SAMPLE_BYTES = 1024 * 1024
SAMPLE_ROWS = 200  # records the dialect and the layout are decided on
FIELD_LIMIT = 8 * 1024 * 1024  # characters in one field: an unbalanced quote must not swallow the whole file
MAX_COLUMNS = 16_384  # Excel's limit; wider "tables" are broken files
CELLS_PER_BATCH = 2_000_000  # keeps a record batch's size bounded for wide tables
DELIMITERS = (",", ";", "\t", "|")
QUOTES = ('"', "'")
EXTENSION_DELIMITER = {".csv": ",", ".tsv": "\t", ".tab": "\t", ".psv": "|"}
# Text under a spreadsheet's name: portals and old ERPs save CSV or TSV as ".xls". The bytes say text (sniffing never
# turns a real workbook into text), so it is read as such, with a warning naming the mismatch.
SPREADSHEET_EXTENSIONS = frozenset({".xls", ".xlsx", ".xlsm", ".xlsb", ".ods"})
EXTENSION_SCORE: dict[str | None, float] = {
    ".csv": 0.9,
    ".tsv": 0.9,
    ".tab": 0.9,
    ".psv": 0.9,
    ".txt": 0.6,
    ".dat": 0.4,  # fixed-width files with a copybook (P1-T7) will claim these with a higher score
    None: 0.5,
    **dict.fromkeys(SPREADSHEET_EXTENSIONS, 0.3),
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
SINGLE_BYTE = tuple(c for c in CANDIDATES if c not in MULTI_BYTE)
CHAOS_TIE = 0.02  # charset-normalizer "mess" scores this close are a tie
# A sample that is not UTF-8 is UTF-8 mixed with a code page (mixedtext) when at least this many of its non-ASCII
# sequences, and this share of them, are valid multi-byte UTF-8.
MIXED_MIN_SEQUENCES = 2
MIXED_SHARE = 0.2
MULTI_BYTE_EVIDENCE = 3  # non-ASCII characters a multi-byte reading needs before it outranks single-byte ones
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


def _plain_code_page(sample: bytes, candidates: Sequence[str]) -> str | None:
    """When charset-normalizer gives up (a few non-ASCII bytes in a short file): the single-byte candidate whose
    reading looks cleanest, among those that read it without control characters (binary junk reads with them)."""
    best: tuple[tuple[int, int], str] | None = None
    for name in candidates:
        if name in MULTI_BYTE:
            continue
        try:
            text = sample.decode(name)
        except UnicodeDecodeError:
            continue
        if any(unicodedata.category(c) == "Cc" and c not in "\t\r\n" for c in text):
            continue
        score = (oddness(text), CANDIDATES.index(name))
        if best is None or score < best[0]:
            best = (score, name)
    return best[1] if best else None


def _code_page(sample: bytes, candidates: Sequence[str]) -> str | None:
    """The most likely of ``candidates`` for a sample that is not UTF-8, or None when none fits."""
    matches = list(from_bytes(sample, cp_isolation=list(candidates)))
    if not matches:
        return _plain_code_page(sample, candidates)
    best = min(m.chaos for m in matches)
    names = {
        name
        for m in matches
        if m.chaos <= best + CHAOS_TIE
        for name in [m.encoding, *m.could_be_from_charset]
        if name in candidates
    }
    if not names:
        return None

    def rank(name: str) -> tuple[int, bool, int]:
        text = sample.decode(name, "replace")
        # A clean multi-byte decoding is much stronger evidence than a single-byte one (Korean also decodes as
        # Thai), once it holds a few characters: one byte before a "|" also reads as a Shift-JIS character.
        strong = name in MULTI_BYTE and len(_NON_ASCII.findall(text)) >= MULTI_BYTE_EVIDENCE
        return oddness(text), not strong, CANDIDATES.index(name)

    return min(names, key=rank)


def _mixed(sample: bytes, single: str | None) -> str | None:
    """``utf-8-or-<code page>`` when the sample is UTF-8 with lines in a single-byte code page (``mixedtext``).

    Single-byte text almost never holds valid multi-byte UTF-8 sequences, but text in Japanese, Chinese or Korean
    code pages does, and so can Cyrillic: hence a multi-byte reading wins outright, the UTF-8 sequences must be a
    fair share of the non-ASCII ones, most of them must be letters the code page has (both programs wrote the same
    kind of data; accidental sequences read as CJK or Armenian), and the mixed reading must look at least as
    plausible as the single one."""
    if single in MULTI_BYTE:
        return None
    valid, invalid = utf8_shape(sample)
    if valid < MIXED_MIN_SEQUENCES or valid < MIXED_SHARE * (valid + invalid):
        return None
    # The other program's part is often a few bytes: charset statistics mean nothing there, the plain score does.
    code_page = _plain_code_page(without_utf8(sample), SINGLE_BYTE) or "cp1252"
    if 2 * _encodable(utf8_characters(sample), code_page) < valid:
        return None
    mixed = mixed_name(code_page)
    if single is not None and oddness(sample.decode(mixed, "replace")) > oddness(
        sample.decode(single, "replace")
    ):
        return None
    return mixed


def _encodable(chars: Sequence[str], code_page: str) -> int:
    count = 0
    for char in chars:
        try:
            char.encode(code_page)
        except UnicodeEncodeError:
            continue
        count += 1
    return count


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
    single = _code_page(sample, CANDIDATES)
    found = _mixed(sample, single) or single
    if found is None:
        raise ParseError(UNKNOWN_ENCODING, "no supported text encoding fits the start of the file")
    return found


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


def _sample_records(text: str, dialect: Dialect) -> list[tuple[list[str], int]]:
    """The first records of ``text`` read with ``dialect``, each with the number of lines it spans."""
    records: list[tuple[list[str], int]] = []
    reader = _reader(io.StringIO(text, newline=""), dialect)
    seen = 0
    try:
        for row in reader:
            lines, seen = reader.line_num - seen, reader.line_num
            if row:  # blank lines say nothing; ",,," does (three empty fields)
                records.append((row, lines))
                if len(records) == SAMPLE_ROWS:
                    break
    except csv.Error:
        pass  # what parsed before the error still counts; the real pass reports the error
    return records


def _modal_width(rows: Sequence[Sequence[str]]) -> tuple[int, int]:
    """The most common field count (the larger one on a tie) and how many rows have it."""
    widths = Counter(len(r) for r in rows)
    width, count = max(widths.items(), key=lambda kv: (kv[1], kv[0]))
    return width, count


def _mostly_wrapped(rows: Sequence[Sequence[str]]) -> bool:
    """Whether more than half the non-empty fields start and end with the same quote character."""
    fields = [f for r in rows for f in r if f]
    wrapped = sum(1 for f in fields if len(f) > 1 and f[0] == f[-1] and f[0] in QUOTES)
    return 2 * wrapped > len(fields)


def sniff_dialect(text: str, extension: str | None = None) -> Dialect:
    """A dialect that splits at least half the records into several fields beats one that does not (a title and a
    few ragged rows must not make "one field per row" look consistent); then the share of the sample's lines in
    records with the most common field count decides. Lines, not records: a reading that cuts a quoted line break
    in two gains a record of the full width for free (``3,"multi`` then ``line"``). A single column whose values
    sometimes hold a comma stays a single column."""
    preferred = EXTENSION_DELIMITER.get(extension or "", ",")
    best, best_key = Dialect(preferred, '"'), (False, 0.0, False, False, 0, 0)
    for qi, quote in enumerate(QUOTES):
        for di, delimiter in enumerate(DELIMITERS):
            dialect = Dialect(delimiter, quote)
            records = _sample_records(text, dialect)
            if not records:
                continue
            rows = [row for row, _ in records]
            multi = [r for r in rows if len(r) > 1]
            split = 2 * len(multi) >= len(rows)
            width, _ = _modal_width(multi if split else rows)
            share = sum(n for r, n in records if len(r) == width) / sum(n for _, n in records)
            # When the field counts cannot tell, a reading that leaves most fields wrapped in quotes is the wrong one
            # ('a','b' read with "): a file quoting all its fields with ' (SQL-style exports). A few wrapped values
            # are not enough: 'n/a' may be a value.
            key = (
                split,
                round(share, 4),
                not _mostly_wrapped(rows),
                delimiter == preferred,
                -qi,
                -di,
            )
            if key > best_key:
                best, best_key = dialect, key
    return best


# ----------------------------------------------------------------------------------------------------- layout
def looks_like_header(first: Sequence[str], rest: Sequence[Sequence[str]]) -> bool:
    """Whether a record of strings is a header above the records below it (``layout.is_header``)."""
    return is_header([cell_kind(c) for c in first], [[cell_kind(c) for c in r] for r in rest])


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
    need = needed_filled(modal)
    start = next((i for i, row in enumerate(rows[:PREAMBLE_ROWS]) if _filled(row) >= need), 0)
    # A paged report's page line ("Page,1") fills enough cells to pass for the header: a record shorter than the table
    # goes to the preamble when the next one has the full width and is clearly a header over the records below.
    while start + 1 < min(len(rows), PREAMBLE_ROWS) and len(_trimmed(rows[start])) < modal <= len(
        rows[start + 1]
    ):
        below = [[cell_kind(c) for c in r] for r in rows[start + 2 :]]
        if header_votes([cell_kind(c) for c in rows[start + 1]], below) <= 0:
            break
        start += 1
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
    repeated: int = 0  # header rows repeated inside the table (a paged report)
    markers: int = 0  # page or title lines repeated inside the table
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
            reset_fallback()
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
            if source.sniff.extension in SPREADSHEET_EXTENSIONS:
                warnings.append(
                    f"the file is named {source.sniff.extension} but holds delimited text; read as text"
                )
            meta = TableMeta.from_headers(TABLE, locator, headers, warnings)
            # A paged report repeats its header, and its page or title lines, on every page.
            repeated_header = _trimmed(first) if layout.header else None
            preamble_firsts = {row[0] for _, row in head[: layout.start] if row and row[0].strip()}

            def rows() -> Iterator[tuple[Sequence[str | None], str]]:
                for line, row in itertools.chain(body, records):
                    if not _filled(row):
                        counts.skipped += 1
                        continue
                    if repeated_header is not None and _trimmed(row) == repeated_header:
                        quarantine(line, REPEATED_HEADER, row)
                        counts.repeated += 1
                        continue
                    if row[0] in preamble_firsts and len(_trimmed(row)) < width:
                        quarantine(line, PREAMBLE, row)
                        counts.markers += 1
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
                if counts.repeated:
                    meta.warnings.append(f"{_count(counts.repeated, 'repeated header row')} {_MOVED}")
                if counts.markers:
                    meta.warnings.append(
                        f"{_count(counts.markers, 'row')} repeating the lines before the table {_MOVED}"
                    )
                if mixed := fallback_warning(encoding):
                    meta.warnings.append(mixed)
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

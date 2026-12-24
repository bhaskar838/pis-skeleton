"""Fixed-width and mainframe files described by a COBOL copybook (P1-T7d, SPEC §5.7, ADR-0033).

A data file and its copybook arrive together in an archive (``CUSTOMERS.DAT`` beside ``CUSTOMERS.CPY``): the archive
step pairs them, like a dBase table and its memo file, and the sandbox hands the copybook over as
``ParseSource.memo``. Without its copybook a fixed-width file has no columns to find.

1. **Compile.** The copybook's data description entries (levels 01–49 and 77; 66 and 88 hold no data) become a
   record layout: groups and elementary items with ``PICTURE``, ``USAGE``, ``OCCURS`` (``DEPENDING ON`` too),
   ``REDEFINES`` and ``SIGN``. Fixed-format source (sequence area, indicator column, identification area) and free
   format are both read; ``VALUE`` clauses are skipped. Several 01 records describe the same record area, as they
   do under one FD: they are alternatives of one another, like ``REDEFINES``.
2. **Frame.** Records are found as variable-length records with record descriptor words (RDW, a z/OS transfer with
   ``RDW``), as lines (a fixed-width text file), or as fixed-length records of the layout's length.
3. **Decode.** The code page is EBCDIC (cp037; cp500 or cp1140 when the copybook says ``DCS-CODEPAGE: CP500``) or
   ASCII, whichever the data's DISPLAY fields read as. Every elementary item is a column (``FILLER`` holds none):

   * alphanumeric and edited items: their text, trailing spaces removed;
   * zoned decimal (DISPLAY numeric, sign overpunched or separate), packed decimal (``COMP-3``, ``COMP-6``) and
     binary (``COMP``, ``COMP-4``, ``COMP-5``, ``BINARY``): the number as a plain decimal (``-1234.50`` for
     ``S9(5)V99``), the implied decimal point and ``P`` scaling applied;
   * ``COMP-1``/``COMP-2``: IBM hexadecimal floating point (EBCDIC files) or IEEE (ASCII files);
   * ``NATIONAL``: UTF-16.

   An item that repeats (``OCCURS``) gives one column per occurrence, ``AMOUNT (1)``, ``AMOUNT (2)``; a name used
   in two groups is qualified with its group (``HOME-ADDRESS.CITY``). Bytes that are not a valid number for their
   item are kept as hex (``x'40F1C2'``) and counted in a warning, never dropped; so are a record's bytes beyond the
   layout (``_rest``) and a file's last bytes that are not a whole record (``quarantined rows``).

Rows locate as ``record=12`` (``line=12`` for text). Errors carry line numbers and counts, never copybook or file
content.
"""

from __future__ import annotations

import codecs
import itertools
import re
import struct
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import IO

import pyarrow as pa

from parse_worker.contracts import (
    CORRUPT_FILE,
    NO_TABLES_FOUND,
    STRUCTURE_TOO_COMPLEX,
    TOO_MANY_COLUMNS,
    UNSUPPORTED_FORMAT,
    SniffResult,
)
from parse_worker.formats.base import (
    ExtractedTable,
    LocatorValue,
    ParseError,
    ParseSource,
    TableMeta,
    record_batches,
    row_locator,
)
from parse_worker.formats.structured import MAX_COLUMNS, QUARANTINE

COPYBOOK_LIMIT = 1024 * 1024  # bytes of copybook source; real ones are a few KB
MAX_RECORD = 1024 * 1024  # bytes in one record (z/OS allows 32,760 for RECFM=VB; spanned records go further)
MAX_OCCURS = 100_000
MAX_DEPTH = 49
RDW_PROBE = 1000  # records whose descriptor words must chain before a file is read as variable-length
CODE_PAGES = {"CP037": "cp037", "CP500": "cp500", "CP1140": "cp1140", "IBM037": "cp037", "IBM500": "cp500"}
DEFAULT_EBCDIC = "cp037"
COPYBOOK = "copybook"  # the parser, and the sniff format of a copybook file (.cpy)
# what a copybook's data file sniffs as
DATA_FORMATS = frozenset({"binary", "ebcdic-text", "text", "printed", "log"})
REST = "_rest"
UNNAMED = "RECORD"  # the record of a copybook whose entries start below level 01
HEX_SAMPLE = 64 * 1024  # bytes of a file's tail kept (as hex) in its quarantined row
UTF8_BOM = b"\xef\xbb\xbf"

_DIRECTIVE = re.compile(r"DCS-CODEPAGE\s*:\s*([A-Z0-9-]+)", re.IGNORECASE)
_LEVEL = re.compile(r"^\d{1,2}$")
EBCDIC_TEXT = frozenset(  # code page 037: space, punctuation, a-z, A-Z, 0-9
    {
        *(
            0x40,
            0x4B,
            0x4C,
            0x4D,
            0x4E,
            0x50,
            0x5B,
            0x5C,
            0x5D,
            0x5E,
            0x60,
            0x61,
            0x6B,
            0x6C,
            0x6D,
            0x6E,
            0x6F,
        ),
        *(0x7A, 0x7B, 0x7C, 0x7D, 0x7E, 0x7F),
        *range(0x81, 0x8A),
        *range(0x91, 0x9A),
        *range(0xA2, 0xAA),
        *range(0xC1, 0xCA),
        *range(0xD1, 0xDA),
        *range(0xE2, 0xEA),
        *range(0xF0, 0xFA),
    }
)


class CopybookError(ValueError):
    """The copybook cannot be compiled; the message names a line number, never the copybook's text."""


# ============================================================================================== source text
def _fixed_format(lines: list[str]) -> bool:
    """Columns 1–6 sequence area, 7 indicator, 8–72 code, 73–80 identification: when every line fits that shape."""
    seen = False
    for line in lines:
        if not line.strip():
            continue
        if len(line) > 80 or len(line) < 7 or line[6] not in " *-/dD":
            return False
        seen = True
    return seen


def code_lines(text: str) -> list[tuple[int, str]]:
    """Each line's code with its number: comments, sequence and identification areas removed, continuations joined."""
    lines = text.expandtabs(8).splitlines()
    fixed = _fixed_format(lines)
    out: list[tuple[int, str]] = []
    for number, line in enumerate(lines, start=1):
        if fixed:
            indicator, code = line[6:7], line[7:72]
            if indicator in ("*", "/", "d", "D"):
                continue
            if indicator == "-" and out:  # a continued literal or word: joined to the line before
                prev_number, prev = out[-1]
                piece = code.strip()
                if piece[:1] in ("'", '"'):
                    piece = piece[1:]
                    prev = prev.rstrip()
                    if prev[-1:] in ("'", '"'):
                        prev = prev[:-1]
                out[-1] = (prev_number, prev + piece)
                continue
        else:
            stripped = line.lstrip()
            if stripped.startswith(("*", "/")):
                continue
            code = line
        code = _inline_comment(code)
        if code.strip():
            out.append((number, code))
    return out


def _inline_comment(code: str) -> str:
    """Code before a ``*>`` comment that is not inside a literal."""
    quote = ""
    for i, c in enumerate(code):
        if quote:
            if c == quote:
                quote = ""
        elif c in ("'", '"'):
            quote = c
        elif c == "*" and code[i + 1 : i + 2] == ">":
            return code[:i]
    return code


def _words(code: str) -> Iterator[str]:
    """Words of one line; a literal is one word; a period followed by a space ends a sentence (``.``)."""
    i, n = 0, len(code)
    while i < n:
        c = code[i]
        if c.isspace():
            i += 1
            continue
        if c in ("'", '"'):
            j = i + 1
            while j < n and code[j] != c:
                j += 1
            yield code[i : j + 1]
            i = j + 1
            continue
        j = i
        while j < n and not code[j].isspace():
            j += 1
        word = code[i:j]
        i = j
        word = word.rstrip(",;")  # a separator comma or semicolon (followed by a space)
        if word.endswith("."):
            if word[:-1]:
                yield word[:-1].rstrip(",;")
            yield "."
        elif word:
            yield word


def sentences(text: str) -> Iterator[tuple[int, list[str]]]:
    """``(line, words)`` for every period-terminated sentence; a last one without its period counts too."""
    words: list[str] = []
    first = 0
    for number, code in code_lines(text):
        for word in _words(code):
            if word == ".":
                if words:
                    yield first, words
                words = []
                continue
            if not words:
                first = number
            words.append(word)
    if words:
        yield first, words


# ================================================================================================= layout
_USAGES = {
    "DISPLAY": "DISPLAY",
    "COMP": "BINARY",
    "COMPUTATIONAL": "BINARY",
    "COMP-4": "BINARY",
    "COMPUTATIONAL-4": "BINARY",
    "COMP-5": "BINARY",
    "COMPUTATIONAL-5": "BINARY",
    "BINARY": "BINARY",
    "COMP-3": "PACKED",
    "COMPUTATIONAL-3": "PACKED",
    "PACKED-DECIMAL": "PACKED",
    "COMP-6": "UPACKED",
    "COMPUTATIONAL-6": "UPACKED",
    "COMP-1": "FLOAT4",
    "COMPUTATIONAL-1": "FLOAT4",
    "COMP-2": "FLOAT8",
    "COMPUTATIONAL-2": "FLOAT8",
    "NATIONAL": "NATIONAL",
    "DISPLAY-1": "DBCS",
    "INDEX": "INDEX",
    "POINTER": "INDEX",
}
_CLAUSES = frozenset(
    {
        "REDEFINES",
        "OCCURS",
        "PIC",
        "PICTURE",
        "USAGE",
        "SIGN",
        "LEADING",
        "TRAILING",
        "SYNC",
        "SYNCHRONIZED",
        "JUST",
        "JUSTIFIED",
        "BLANK",
        "VALUE",
        "VALUES",
        "GLOBAL",
        "EXTERNAL",
        "RENAMES",
        "IS",
        *_USAGES,
    }
)


@dataclass
class Item:
    """One data description entry. Sizes are of one occurrence; ``occurs`` is the most occurrences."""

    level: int
    name: str
    line: int
    pic: str | None = None
    usage: str | None = None  # normalised (_USAGES values); None: inherited from the group, else DISPLAY
    occurs: int = 1
    occurs_min: int = 1
    depending: str | None = None
    redefines: str | None = None
    sign_leading: bool | None = None
    sign_separate: bool = False
    children: list[Item] = field(default_factory=list)
    # set by _measure
    kind: str = ""  # group, text, national, dbcs, zoned, packed, upacked, binary, float, edited, index
    size: int = 0
    digits: int = 0
    scale: int = 0
    signed: bool = False

    @property
    def filler(self) -> bool:
        return self.name.upper() == "FILLER"


@dataclass
class Layout:
    """A compiled copybook: its record (several 01s are alternatives of one record area) and what it said."""

    name: str
    record: Item
    size: int  # bytes, with every OCCURS DEPENDING ON at its most
    variable: bool  # some OCCURS DEPENDING ON: records differ in length
    code_page: str | None  # from a DCS-CODEPAGE directive
    warnings: list[str]


def _entry(line: int, words: list[str], warnings: dict[str, int]) -> Item | None:
    level = int(words[0])
    if level in (66, 88):
        return None  # a condition name or a RENAMES alias: no storage of its own
    if level == 77:
        level = 1
    if not (1 <= level <= 49):
        raise CopybookError(f"line {line}: level {level} is not a data description level")
    rest = words[1:]
    if rest and rest[0].upper() not in _CLAUSES:
        name, rest = rest[0], rest[1:]
    else:
        name = "FILLER"  # COBOL 2002: an entry may omit its name
    item = Item(level, name, line)
    i = 0

    def next_word() -> str:
        nonlocal i
        if i >= len(rest):
            raise CopybookError(f"line {line}: a clause is incomplete")
        word = rest[i]
        i += 1
        return word

    def optional(*names: str) -> None:
        nonlocal i
        while i < len(rest) and rest[i].upper() in names:
            i += 1

    while i < len(rest):
        word = next_word().upper()
        if word == "REDEFINES":
            item.redefines = next_word().upper()
        elif word == "OCCURS":
            low = next_word()
            if not low.isdigit():
                raise CopybookError(f"line {line}: OCCURS needs a number")
            item.occurs = item.occurs_min = int(low)
            if i < len(rest) and rest[i].upper() == "TO":
                i += 1
                high = next_word()
                if not high.isdigit():
                    raise CopybookError(f"line {line}: OCCURS ... TO needs a number")
                item.occurs = int(high)
            optional("TIMES")
            if i < len(rest) and rest[i].upper() == "DEPENDING":
                i += 1
                optional("ON")
                item.depending = next_word().upper()
            while i < len(rest) and rest[i].upper() in ("ASCENDING", "DESCENDING", "INDEXED"):
                i += 1
                optional("KEY", "BY", "IS")
                while (
                    i < len(rest)
                    and rest[i].upper() not in _CLAUSES
                    and rest[i].upper()
                    not in (
                        "ASCENDING",
                        "DESCENDING",
                        "INDEXED",
                    )
                ):
                    i += 1
            if item.occurs > MAX_OCCURS or item.occurs < item.occurs_min or item.occurs < 1:
                raise CopybookError(f"line {line}: OCCURS is out of range")
        elif word in ("PIC", "PICTURE"):
            optional("IS")
            item.pic = next_word().upper()
        elif word == "USAGE":
            optional("IS")
            usage = next_word().upper()
            if usage not in _USAGES:
                raise CopybookError(f"line {line}: USAGE {usage[:20]} is not supported")
            item.usage = _USAGES[usage]
        elif word in _USAGES:
            item.usage = _USAGES[word]
        elif word in ("SIGN", "LEADING", "TRAILING"):
            if word == "SIGN":
                optional("IS")
                word = next_word().upper()
            if word not in ("LEADING", "TRAILING"):
                raise CopybookError(f"line {line}: SIGN needs LEADING or TRAILING")
            item.sign_leading = word == "LEADING"
            if i < len(rest) and rest[i].upper() == "SEPARATE":
                i += 1
                item.sign_separate = True
                optional("CHARACTER")
        elif word in ("SYNC", "SYNCHRONIZED"):
            optional("LEFT", "RIGHT")
            warnings["SYNCHRONIZED is read without slack bytes"] = (
                warnings.get("SYNCHRONIZED is read without slack bytes", 0) + 1
            )
        elif word in ("JUST", "JUSTIFIED"):
            optional("RIGHT")
        elif word == "BLANK":
            optional("WHEN")
            optional("ZERO", "ZEROS", "ZEROES")
        elif word in ("VALUE", "VALUES"):
            while i < len(rest) and rest[i].upper() not in _CLAUSES - {"IS"}:
                i += 1  # literals, THRU, ALL: what the item starts as in a program, not what a file holds
        elif word in ("GLOBAL", "EXTERNAL", "IS"):
            continue
        else:
            key = "words the layout does not use are ignored"
            warnings[key] = warnings.get(key, 0) + 1
    return item


def _expand_pic(pic: str, line: int) -> str:
    out: list[str] = []
    i, n = 0, len(pic)
    while i < n:
        c = pic[i]
        i += 1
        if i < n and pic[i] == "(":
            end = pic.find(")", i)
            count = pic[i + 1 : end] if end > 0 else ""
            if not count.isdigit() or not 0 < int(count) <= MAX_RECORD:
                raise CopybookError(f"line {line}: a PICTURE repeat count is invalid")
            out.append(c * int(count))
            i = end + 1
        else:
            out.append(c)
        if sum(len(p) for p in out) > MAX_RECORD:
            raise CopybookError(f"line {line}: a PICTURE is longer than a record can be")
    return "".join(out)


_NUMERIC = frozenset("9SVP")
_EDITING = frozenset("9SVPZ*+-.,B0/$CRDE")


def _picture(item: Item) -> None:
    """Kind, size, digits and scale of an elementary item from its PICTURE and USAGE."""
    usage = item.usage or "DISPLAY"
    line = item.line
    if usage in ("FLOAT4", "FLOAT8"):
        item.kind, item.size = "float", 4 if usage == "FLOAT4" else 8
        return
    if usage == "INDEX":
        item.kind, item.size = "index", 4
        return
    if item.pic is None:
        raise CopybookError(f"line {line}: an elementary item has no PICTURE")
    pic = _expand_pic(item.pic, line)
    symbols = set(pic)
    if "N" in symbols:
        item.kind, item.size = "national", 2 * pic.count("N")
        return
    if "G" in symbols:
        item.kind, item.size = "dbcs", 2 * pic.count("G")
        return
    if symbols & set("AX"):
        item.kind, item.size = "text", len(pic)
        return
    if not symbols <= _EDITING:
        raise CopybookError(f"line {line}: the PICTURE has symbols that are not supported")
    if symbols <= _NUMERIC:
        item.signed = "S" in symbols
        body = pic.replace("S", "")
        item.digits = body.count("9")
        if not 0 < item.digits <= 38:
            raise CopybookError(f"line {line}: a numeric PICTURE needs 1 to 38 digits")
        if "V" in body:
            right = body.partition("V")[2]
            item.scale = right.count("9") + right.count("P")
        elif body.startswith("P"):
            item.scale = len(body)  # PP99: the decimal point is before the Ps
        else:
            item.scale = -body.count("P")  # 99PP: the value is in hundreds
        if usage == "DISPLAY":
            item.kind = "zoned"
            item.size = item.digits + (1 if item.signed and item.sign_separate else 0)
        elif usage == "PACKED":
            item.kind, item.size = "packed", item.digits // 2 + 1
        elif usage == "UPACKED":
            item.kind, item.size = "upacked", (item.digits + 1) // 2
        elif usage == "BINARY":
            item.kind = "binary"
            item.size = 2 if item.digits <= 4 else 4 if item.digits <= 9 else 8 if item.digits <= 18 else 0
            if not item.size:
                raise CopybookError(f"line {line}: a binary item has more than 18 digits")
        else:
            raise CopybookError(f"line {line}: a numeric item cannot be {usage}")
        return
    if usage != "DISPLAY":
        raise CopybookError(f"line {line}: an edited PICTURE must be DISPLAY")
    item.kind, item.size = "edited", len(pic) - pic.count("V") - pic.count("P")


def _measure(item: Item, usage: str | None, sign: tuple[bool | None, bool], depth: int) -> int:
    """Sizes of the item and everything below it; groups pass USAGE and SIGN down. Returns the size with OCCURS."""
    if depth > MAX_DEPTH:
        raise CopybookError(f"line {item.line}: groups are nested too deeply")
    if item.usage is None:
        item.usage = usage
    if item.sign_leading is None:
        item.sign_leading, item.sign_separate = sign[0], sign[1] or item.sign_separate
    if not item.children:
        _picture(item)
        return item.size * item.occurs
    if item.pic is not None:
        raise CopybookError(f"line {item.line}: a group cannot have a PICTURE")
    item.kind = "group"
    ends: dict[str, tuple[int, int]] = {}  # name -> (start, end) of the children it could be redefined from
    cursor = end = 0
    for child in item.children:
        span = _measure(child, item.usage, (item.sign_leading, item.sign_separate), depth + 1)
        if child.redefines is not None:
            target = ends.get(child.redefines)
            if target is None:
                raise CopybookError(f"line {child.line}: REDEFINES names no earlier item of its group")
            start = target[0]
            end = max(end, start + span)
        else:
            start = cursor
            cursor += span
            end = max(end, cursor)
        if not child.filler:
            ends[child.name.upper()] = (start, start + span)
    item.size = end
    if item.size > MAX_RECORD:
        raise CopybookError(f"line {item.line}: the record is longer than {MAX_RECORD:,} bytes")
    return item.size * item.occurs


def compile_copybook(text: str) -> Layout:
    """The record layout a copybook describes. Raises ``CopybookError``."""
    warnings: dict[str, int] = {}
    tops: list[Item] = []
    stack: list[Item] = []
    ignored = 0
    for line, words in sentences(text):
        if not _LEVEL.match(words[0]):
            ignored += 1  # FD/SD headers, COPY, REPLACE, divisions: not data descriptions
            continue
        item = _entry(line, words, warnings)
        if item is None:
            continue
        if (
            not tops and item.level != 1
        ):  # a copybook that starts below 01 (05 ...): its items form one record
            root = Item(1, UNNAMED, line)
            tops.append(root)
            stack.append(root)
        while stack and stack[-1].level >= item.level:
            stack.pop()
        if item.level == 1 or not stack:
            item.level = 1
            tops.append(item)
        else:
            stack[-1].children.append(item)
        stack.append(item)
    if not tops:
        raise CopybookError("the copybook has no data description entries")
    code_page = None
    found = _DIRECTIVE.search(text)
    if found:
        code_page = CODE_PAGES.get(found.group(1).upper())
        if code_page is None:
            raise CopybookError("DCS-CODEPAGE names a code page that is not supported")
    if len(tops) == 1:
        record = tops[0]
    else:  # several 01 records share one record area: each after the first redefines the first
        record = Item(1, tops[0].name, tops[0].line, children=tops)
        for alternative in tops[1:]:
            alternative.redefines = tops[0].name.upper()
        if tops[0].filler:
            raise CopybookError(f"line {tops[0].line}: the first 01 record needs a name")
        for top in tops:
            top.level = 2
    _measure(record, None, (None, False), 0)
    if record.size == 0:
        raise CopybookError("the copybook describes a record of no bytes")
    notes = [f"{key} ({count:,})" for key, count in sorted(warnings.items())]
    if ignored:
        notes.append(f"{ignored:,} statement(s) of the copybook are not data descriptions and are ignored")
    variable = _has_depending(record)
    return Layout(record.name, record, record.size, variable, code_page, notes)


def _has_depending(item: Item) -> bool:
    return item.depending is not None or any(_has_depending(c) for c in item.children)


# ================================================================================================= columns
@dataclass(frozen=True)
class Column:
    name: str
    item: Item
    indices: tuple[int, ...]  # which occurrence: (2,) for AMOUNT (2), () when the item does not repeat
    source_type: str


NUMERIC_KINDS = frozenset({"zoned", "packed", "upacked", "binary"})
DISPLAY_KINDS = frozenset({"text", "zoned", "edited"})


def _source_type(item: Item) -> str:
    if item.kind in NUMERIC_KINDS:
        if item.scale > 0:
            return f"decimal({max(item.digits, item.scale)},{item.scale})"
        return "integer" if item.scale == 0 else f"decimal({item.digits - item.scale},0)"
    if item.kind == "float":
        return "float"
    if item.kind in ("index", "dbcs"):
        return "binary"
    return "string"


def _repeats(item: Item) -> bool:
    return item.occurs > 1 or item.depending is not None


def columns_of(layout: Layout) -> list[Column]:
    """One column per elementary item and occurrence (``FILLER`` has none); a name two items share is qualified
    with the group each is in (``HOME-ADDRESS.CITY``)."""
    found: list[tuple[str, Item, tuple[int, ...]]] = []  # (group, item, indices)

    def walk(item: Item, group: str, indices: tuple[int, ...]) -> None:
        for n in range(1, item.occurs + 1):
            here = (*indices, n) if _repeats(item) else indices
            if item.kind == "group":
                inner = group if item is layout.record or item.filler else item.name
                for child in item.children:
                    walk(child, inner, here)
            elif not item.filler:
                found.append((group, item, here))

    walk(layout.record, "", ())
    owners: dict[str, set[int]] = {}
    for _, item, _ in found:
        owners.setdefault(item.name.upper(), set()).add(id(item))
    columns: list[Column] = []
    for group, item, indices in found:
        name = item.name
        if len(owners[item.name.upper()]) > 1 and group:
            name = f"{group}.{name}"
        if indices:
            name += f" ({', '.join(map(str, indices))})"
        columns.append(Column(name, item, indices, _source_type(item)))
        if len(columns) > MAX_COLUMNS:
            raise ParseError(TOO_MANY_COLUMNS, f"the copybook describes more than {MAX_COLUMNS:,} columns")
    return columns


# ================================================================================================= values
_OVERPUNCH = {c: (d, False) for d, c in enumerate("{ABCDEFGHI")} | {
    c: (d, True) for d, c in enumerate("}JKLMNOPQR")
}
_OVERPUNCH |= {
    c: (d, True) for d, c in enumerate("pqrstuvwxy")
}  # ASCII systems that set the 0x70 zone for minus


class InvalidValueError(ValueError):
    """Bytes that are not a value of their item."""


def plain_decimal(digits: str, negative: bool, scale: int) -> str:
    """``"0012345", True, 2`` → ``"-123.45"``; P scaling (a negative scale) appends zeros."""
    if scale < 0:
        digits += "0" * -scale
        scale = 0
    digits = digits.lstrip("0")
    if scale:
        digits = digits.rjust(scale + 1, "0")
        text = f"{digits[:-scale]}.{digits[-scale:]}"
    else:
        text = digits or "0"
    return f"-{text}" if negative and text.strip("0.") else text


def hex_of(raw: bytes) -> str:
    return f"x'{raw.hex().upper()}'"


def zoned(text: str, item: Item) -> str | None:
    """A DISPLAY numeric item from its characters. An EBCDIC overpunched sign reads as ``{``, ``A``–``I`` (plus) or
    ``}``, ``J``–``R`` (minus) in cp037, the same letters ASCII COBOL writes."""
    if not text.strip():
        return None  # an empty numeric field: common in extracts
    negative = False
    if item.signed and item.sign_separate:
        sign, body = (text[0], text[1:]) if item.sign_leading else (text[-1], text[:-1])
        if sign not in "+- ":
            raise InvalidValueError
        negative = sign == "-"
    else:
        body = text
        if item.signed:
            at = 0 if item.sign_leading else len(body) - 1
            punched = _OVERPUNCH.get(body[at])
            if punched is not None:
                digit, negative = punched
                body = f"{body[:at]}{digit}{body[at + 1 :]}"
        elif body[-1:] in "{ABCDEFGHI" and body[-1:]:  # an unsigned field written with a plus overpunch
            body = body[:-1] + str(_OVERPUNCH[body[-1]][0])
    body = body.replace(" ", "0")  # spaces in place of leading zeros
    if not (body.isascii() and body.isdigit()):
        raise InvalidValueError
    return plain_decimal(body, negative, item.scale)


def _unwritten(raw: bytes) -> bool:
    """Spaces (EBCDIC or ASCII) or low-values all through: no amount was written."""
    return len(set(raw)) == 1 and raw[0] in (0x40, 0x20, 0x00)


def packed(raw: bytes, item: Item) -> str | None:
    """COMP-3: two digits a byte, the sign in the last half-byte (C, A, E, F plus; D, B minus). COMP-6: no sign."""
    nibbles = raw.hex().upper()
    negative = False
    if item.kind == "packed":
        nibbles, sign = nibbles[:-1], nibbles[-1:]
        if sign not in ("A", "B", "C", "D", "E", "F"):
            if _unwritten(raw):
                return None
            raise InvalidValueError
        negative = sign in ("B", "D")
    if not nibbles.isdigit():
        if _unwritten(raw):
            return None
        raise InvalidValueError
    return plain_decimal(nibbles, negative, item.scale)


def binary(raw: bytes, item: Item) -> str:
    value = int.from_bytes(raw, "big", signed=item.signed)
    return plain_decimal(str(abs(value)), value < 0, item.scale)


def ibm_float(raw: bytes) -> str:
    """IBM System/360 hexadecimal floating point: a sign bit, a base-16 exponent biased by 64, a fraction."""
    bits = int.from_bytes(raw, "big")
    width = len(raw) * 8
    fraction = bits & ((1 << (width - 8)) - 1)
    if fraction == 0:
        return "0.0"
    exponent = (bits >> (width - 8)) & 0x7F
    value = fraction / (1 << (width - 8)) * 16.0 ** (exponent - 64)
    return repr(-value if bits >> (width - 1) else value)


def ieee_float(raw: bytes) -> str:
    return repr(struct.unpack(">f" if len(raw) == 4 else ">d", raw)[0])


# ================================================================================================= records
class Decoder:
    """Turns one record's bytes into column values. It walks the layout, so an ``OCCURS DEPENDING ON`` moves what
    follows it; a ``REDEFINES`` reads the bytes of the item it names again."""

    def __init__(self, layout: Layout, columns: list[Column], codec: str, ebcdic: bool) -> None:
        self.layout = layout
        self.columns = columns
        self.codec = codec
        self.ebcdic = ebcdic
        self.slots = {(id(c.item), c.indices): n for n, c in enumerate(columns)}
        self.counters = _depending_names(layout.record)
        self.space = b"\x40" if ebcdic else b" "
        self.invalid: dict[int, int] = {}  # column -> values kept as hex

    def text(self, raw: bytes) -> str:
        return raw.decode(self.codec, errors="replace")

    def value(self, item: Item, raw: bytes) -> str | None:
        """Raises ``InvalidValueError`` (or what the conversions raise) when the bytes are not a value of the item."""
        kind = item.kind
        if kind == "text":
            return self.text(raw).rstrip(" \x00")  # trailing spaces and low-values pad the field
        if kind == "edited":
            return self.text(raw).strip(" ")
        if kind == "zoned":
            return zoned(self.text(raw), item)
        if kind in ("packed", "upacked"):
            return packed(raw, item)
        if kind == "binary":
            return binary(raw, item)
        if kind == "float":
            return ibm_float(raw) if self.ebcdic else ieee_float(raw)
        if kind == "national":
            return raw.decode("utf-16-be", errors="replace").rstrip(" ")
        return hex_of(raw)  # DBCS, INDEX and POINTER: no meaning outside the program that wrote them

    def walk(self, record: bytes, values: list[str | None] | None) -> int:
        """Decode ``record`` into ``values`` (or only measure it, with ``None``); returns the bytes the layout
        covered."""
        counts: dict[str, int] = {}

        def visit(item: Item, at: int, indices: tuple[int, ...]) -> int:
            times = item.occurs
            if item.depending is not None:
                found = counts.get(item.depending)
                times = item.occurs if found is None else max(item.occurs_min, min(found, item.occurs))
            repeat = _repeats(item)
            for n in range(1, times + 1):
                here = (*indices, n) if repeat else indices
                if item.kind == "group":
                    cursor = end = at
                    starts: dict[str, int] = {}
                    for child in item.children:
                        start = starts.get(child.redefines, at) if child.redefines else cursor
                        stop = visit(child, start, here)
                        if child.redefines is None:
                            cursor = stop
                        end = max(end, stop)
                        starts[child.name.upper()] = start
                    at = end
                    continue
                slot = self.slots.get((id(item), here)) if values is not None else None
                counter = item.name.upper() in self.counters and item.kind in NUMERIC_KINDS
                if slot is not None or counter:
                    raw = record[at : at + item.size]
                    if len(raw) < item.size:
                        raw += self.space * (item.size - len(raw))
                    try:
                        value = self.value(item, raw)
                    except (InvalidValueError, ValueError, OverflowError, struct.error):
                        value = None
                        if slot is not None:
                            self.invalid[slot] = self.invalid.get(slot, 0) + 1
                            value = hex_of(raw)
                    if slot is not None and values is not None:
                        values[slot] = value
                    if counter and value is not None and value.lstrip("-").isdigit():
                        counts[item.name.upper()] = int(value)
                at += item.size
            return at

        return visit(self.layout.record, 0, ())

    def decode(self, record: bytes) -> tuple[list[str | None], int]:
        values: list[str | None] = [None] * len(self.columns)
        return values, self.walk(record, values)


def _depending_names(item: Item) -> set[str]:
    names = {item.depending} if item.depending else set()
    for child in item.children:
        names |= _depending_names(child)
    return names


def display_spans(layout: Layout) -> list[tuple[int, int]]:
    """Where DISPLAY items sit in a record, every OCCURS at its most (enough to tell EBCDIC from ASCII)."""
    spans: list[tuple[int, int]] = []

    def visit(item: Item, at: int) -> int:
        for _ in range(item.occurs):
            if item.kind == "group":
                cursor = end = at
                starts: dict[str, int] = {}
                for child in item.children:
                    start = starts.get(child.redefines, at) if child.redefines else cursor
                    stop = visit(child, start)
                    if child.redefines is None:
                        cursor = stop
                    end = max(end, stop)
                    starts[child.name.upper()] = start
                at = end
            else:
                if item.kind in DISPLAY_KINDS and not item.filler:
                    spans.append((at, at + item.size))
                at += item.size
        return at

    visit(layout.record, 0)
    return spans


def looks_ebcdic(records: list[bytes], spans: list[tuple[int, int]]) -> bool:
    """Whether the DISPLAY bytes of these records read better as EBCDIC than as ASCII. A layout with no DISPLAY
    item (binary and packed only) is a mainframe file."""
    sample = b"".join(record[a:b] for record in records for a, b in spans)
    if not sample:
        return True
    ebcdic = sum(1 for b in sample if b in EBCDIC_TEXT)
    ascii_ = sum(1 for b in sample if 0x20 <= b < 0x7F)
    return ebcdic > ascii_


def textual(layout: Layout) -> bool:
    """Only DISPLAY items: the file may be text, one record a line."""

    def visit(item: Item) -> bool:
        return all(visit(c) for c in item.children) if item.kind == "group" else item.kind in DISPLAY_KINDS

    return visit(layout.record)


# ================================================================================================= framing
@dataclass(frozen=True)
class Tail:
    """What follows the last whole record: why it is not one, how many bytes, and the first of them."""

    reason: str  # incomplete_record, invalid_record_descriptor
    size: int
    sample: bytes


def rdw_chains(fh: IO[bytes], size: int) -> bool:
    """Whether the file starts with record descriptor words that chain: a 2-byte length (itself included) and two
    zero bytes before each record, for ``RDW_PROBE`` records or to the end."""
    fh.seek(0)
    at = 0
    for _ in range(RDW_PROBE):
        if at == size:
            return at > 0
        head = fh.read(4)
        if len(head) < 4 or head[2:] != b"\0\0":
            return False
        length = int.from_bytes(head[:2], "big")
        if length <= 4 or at + length > size:
            return False
        at += length
        fh.seek(at)
    return True


def _tail(fh: IO[bytes], start: int, reason: str, tails: list[Tail]) -> None:
    fh.seek(0, 2)
    total = fh.tell() - start
    fh.seek(start)
    tails.append(Tail(reason, total, fh.read(HEX_SAMPLE)))


def rdw_records(fh: IO[bytes], tails: list[Tail]) -> Iterator[bytes]:
    """Each record after its descriptor word; from a descriptor that breaks the chain on, the bytes are a tail."""
    fh.seek(0)
    while True:
        start = fh.tell()
        head = fh.read(4)
        if not head:
            return
        length = int.from_bytes(head[:2], "big") - 4 if len(head) == 4 and head[2:] == b"\0\0" else -1
        record = fh.read(length) if length > 0 else b""
        if length <= 0 or len(record) < length:
            _tail(fh, start, "invalid_record_descriptor" if length <= 0 else "incomplete_record", tails)
            return
        yield record


def line_records(fh: IO[bytes], ebcdic: bool) -> Iterator[bytes]:
    """Each line without its break (LF, CR LF; NL or LF in EBCDIC); a UTF-8 byte order mark is not data."""
    fh.seek(0)
    pattern = re.compile(rb"\x15|\x25") if ebcdic else re.compile(rb"\r?\n")
    pending = b""
    first = True
    while block := fh.read(1 << 20):
        if first and not ebcdic and block.startswith(UTF8_BOM):
            block = block[len(UTF8_BOM) :]
        first = False
        pending += block
        parts = pattern.split(pending)
        pending = parts.pop()
        yield from parts
        if len(pending) > MAX_RECORD:
            raise ParseError(CORRUPT_FILE, f"a line is longer than {MAX_RECORD:,} bytes")
    if pending.endswith(b"\r") and not ebcdic:
        pending = pending[:-1]
    if pending:
        yield pending


def fixed_records(fh: IO[bytes], length: int, tails: list[Tail]) -> Iterator[bytes]:
    fh.seek(0)
    while record := fh.read(length):
        if len(record) < length:
            tails.append(Tail("incomplete_record", len(record), record[:HEX_SAMPLE]))
            return
        yield record


# ================================================================================================== parser
def read_copybook(memo: Path) -> Layout:
    """Compile the copybook that came with the file (UTF-8, else Windows-1252)."""
    with memo.open("rb") as fh:
        raw = fh.read(COPYBOOK_LIMIT + 1)
    if len(raw) > COPYBOOK_LIMIT:
        raise ParseError(STRUCTURE_TOO_COMPLEX, f"the copybook is larger than {COPYBOOK_LIMIT // 1024:,} KB")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("cp1252", errors="replace")
    try:
        return compile_copybook(text)
    except CopybookError as exc:
        raise ParseError(CORRUPT_FILE, f"the copybook cannot be compiled ({exc})") from None


@dataclass
class _Read:
    """How the records of one file are read, and what reading them found."""

    framing: str  # rdw, lines, fixed
    codec: str
    ebcdic: bool
    rest: bool = False  # some record has bytes beyond its layout: a _rest column keeps them
    short: int = 0
    long: int = 0
    tails: list[Tail] = field(default_factory=list)

    def records(self, fh: IO[bytes], layout: Layout) -> Iterator[bytes]:
        if self.framing == "rdw":
            return rdw_records(fh, self.tails)
        if self.framing == "lines":
            return line_records(fh, self.ebcdic)
        return fixed_records(fh, layout.size, self.tails)


def _text_codec(sniff: SniffResult, head: bytes) -> str:
    """An ASCII-family file's code page: UTF-8 when its first bytes are, else Windows-1252."""
    if sniff.encoding and sniff.encoding.replace("_", "-").lower().startswith(("utf-16", "utf-32")):
        raise ParseError(UNSUPPORTED_FORMAT, "a fixed-width file in UTF-16 or UTF-32 is not supported")
    try:
        codecs.getincrementaldecoder("utf-8")().decode(head, final=False)
    except UnicodeDecodeError:
        return "cp1252"
    return "utf-8"


def _plan(path: Path, sniff: SniffResult, layout: Layout) -> _Read:
    """Framing and code page, from the first bytes and records."""
    size = path.stat().st_size
    with path.open("rb") as fh:
        rdw = rdw_chains(fh, size)
        records = rdw_records(fh, []) if rdw else fixed_records(fh, layout.size, [])
        sample = list(
            itertools.islice(records, 200)
        )  # a text file's lines are misaligned here, but still text
        ebcdic = (
            bool(layout.code_page)
            or sniff.format == "ebcdic-text"
            or looks_ebcdic(sample, display_spans(layout))
        )
        fh.seek(0)
        head = fh.read(64 * 1024)
    if ebcdic:
        codec = layout.code_page or DEFAULT_EBCDIC
        breaks = b"\x15" in head or b"\x25" in head
    else:
        codec = _text_codec(sniff, head)
        breaks = b"\n" in head
    framing = "rdw" if rdw else "lines" if breaks and textual(layout) else "fixed"
    return _Read(framing, codec, ebcdic)


def _padding(raw: bytes, ebcdic: bool) -> bool:
    """Spaces or low-values: what fills a record past its data, not data."""
    return not raw.strip(b"\x40\x00" if ebcdic else b" \x00")


def _beyond(path: Path, read: _Read, layout: Layout, decoder: Decoder) -> bool:
    """Whether any record has bytes beyond what its layout covers that are not padding."""
    if read.framing == "fixed" and not layout.variable:
        return False  # every record is exactly the layout
    probe = replace(read, tails=[])
    with path.open("rb") as fh:
        for record in probe.records(fh, layout):
            covered = decoder.walk(record, None) if layout.variable else layout.size
            if len(record) > covered and not _padding(record[covered:], read.ebcdic):
                return True
    return False


@dataclass
class CopybookParser:
    """A fixed-width or mainframe data file read with its copybook (``ParseSource.memo``, paired in an archive)."""

    name: str = COPYBOOK
    version: str = "1"
    formats: frozenset[str] = DATA_FORMATS

    def detect(self, sniff: SniffResult) -> float:
        return 0.0  # never chosen by sniffing: only a copybook beside the file makes the file this parser's

    def parse(self, source: ParseSource) -> Iterator[ExtractedTable]:
        if source.memo is None:
            raise ParseError(UNSUPPORTED_FORMAT, "a fixed-width file needs its copybook (.cpy) beside it")
        layout = read_copybook(source.memo)
        columns = columns_of(layout)
        read = _plan(source.path, source.sniff, layout)
        decoder = Decoder(layout, columns, read.codec, read.ebcdic)
        read.rest = _beyond(source.path, read, layout, decoder)
        headers: list[str | None] = [c.name for c in columns]
        types: list[str | None] = [c.source_type for c in columns]
        if read.rest:
            headers.append(REST)
            types.append("binary" if read.ebcdic else "string")
        locator: dict[str, LocatorValue] = {
            "layout": layout.name[:200],
            "record_length": layout.size,
            "records": read.framing,
            "code_page": read.codec,
        }
        meta = TableMeta.from_headers(layout.name[:200], locator, headers, layout.warnings, types)
        warnings = meta.warnings  # the Bronze writer reads them after the rows
        unit = "line" if read.framing == "lines" else "record"

        def rows() -> Iterator[tuple[list[str | None], str]]:
            with source.path.open("rb") as fh:
                for number, record in enumerate(read.records(fh, layout), start=1):
                    values, covered = decoder.decode(record)
                    if len(record) < covered:
                        read.short += 1
                    if read.rest:
                        extra = record[covered:]
                        kept = None
                        if extra and not _padding(extra, read.ebcdic):
                            read.long += 1
                            kept = hex_of(extra) if read.ebcdic else decoder.text(extra).rstrip(" ")
                        values.append(kept)
                    yield values, row_locator(**{unit: number})

        def batches() -> Iterator[pa.RecordBatch]:
            empty = True
            for batch in record_batches(meta.columns, rows()):
                empty = False
                yield batch
            if empty:
                raise ParseError(NO_TABLES_FOUND, "the file holds no whole record")
            for slot, count in sorted(decoder.invalid.items(), key=lambda kv: -kv[1])[:20]:
                warnings.append(
                    f"{count:,} value(s) of {columns[slot].name[:100]} do not fit its PICTURE; they are kept as hex"
                )
            if len(decoder.invalid) > 20:
                warnings.append(f"values of {len(decoder.invalid) - 20:,} more column(s) are kept as hex")
            if read.short:
                warnings.append(
                    f"{read.short:,} record(s) are shorter than the layout; the missing bytes read as spaces"
                )
            if read.long:
                warnings.append(
                    f"{read.long:,} record(s) go on beyond the layout; those bytes are kept in {REST}"
                )
            for tail in read.tails:
                warnings.append(
                    f"the file ends with {tail.size:,} byte(s) that are not a whole record; "
                    "they are counted in quarantined rows"
                )

        yield ExtractedTable(meta, batches())
        if read.tails:
            qmeta = TableMeta.from_headers(
                QUARANTINE, {"layout": layout.name[:200]}, ["reason", "bytes", "hex"]
            )
            rows_ = [([t.reason, str(t.size), hex_of(t.sample)], row_locator(at="end")) for t in read.tails]
            yield ExtractedTable(qmeta, record_batches(qmeta.columns, iter(rows_)))


__all__ = [
    "COPYBOOK",
    "DATA_FORMATS",
    "CopybookParser",
    "Decoder",
    "Layout",
    "columns_of",
    "compile_copybook",
    "read_copybook",
]

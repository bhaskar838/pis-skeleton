"""Printed reports (P5-T5d, ADR-0168 §7): what software that can only print wrote to a file, read back into tables.

A page is laid out for the eye: a firm's name and the report's on every page, a header between two rules, columns kept
apart with spaces, a heading above each group, totals, "continued". The parser reads the file in four passes, each with
little in memory, however long the report:

1. **The paper.** Printer's codes out, overtyped lines put together, tabs as spaces (``parse_worker.printout``);
   written beside the input, each line with its number and its page.
2. **The headers.** Text between two rules, or right above one, that holds no value. The same header on every page is
   one table; another header with rows under it is another table. Without rules, the header is the line of names right
   above the first row, and without one the columns are numbered.
3. **The columns.** Where the rows of a table leave the same places empty, helped by what is drawn (a rule in pieces,
   bars) and by the header: it names the columns, and parts two that some row has run together.
4. **The lines.** Each is a row, or says why not. A row has at least half its columns, or a value where the column
   holds such values. What ran over its column belongs where it begins (a text) or where it ends (a figure); when that
   cannot be told, the line is ``misaligned``. A text's second line joins the row above it. A heading above rows is in
   their last column, ``section``. A total says that it is one, or is the sum of the rows above it.

Nothing is dropped silently (SPEC P12): page heads and titles (``preamble``), repeated headers, totals and any other
line (``note``) go to the quarantine table with their text. Rules and blank lines say nothing, and are only passed over.
Values stay as printed, without the spaces around them. A row's locator is its page and its line in the file.
"""

from __future__ import annotations

import codecs
import io
import json
import math
import re
import tempfile
from collections import Counter, deque
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from itertools import pairwise
from typing import IO, Final

from parse_worker.contracts import CORRUPT_FILE, NO_TABLES_FOUND, TOO_MANY_COLUMNS, SniffResult
from parse_worker.formats.base import (
    ExtractedTable,
    LocatorValue,
    ParseError,
    ParseSource,
    TableMeta,
    normalise_columns,
    record_batches,
    row_locator,
)
from parse_worker.formats.delimited import QUARANTINE, TABLE, detect_encoding
from parse_worker.formats.layout import HEADER_KINDS, VALUE_KINDS, cell_kind
from parse_worker.formats.textio import ERRORS, reset_undecodable, undecodable_warning
from parse_worker.printout import (
    BARS,
    Codes,
    Span,
    digits_aside,
    is_rule,
    spans,
    spans_of_rule,
    typed,
    widest,
    without_codes,
)

SECTION: Final = "section"
PREAMBLE, REPEATED_HEADER, TOTAL, NOTE, MISALIGNED = (
    "preamble",
    "repeated_header",
    "total",
    "note",
    "misaligned",
)
QUARANTINE_HEADERS = ("reason", "text")
SAMPLE_BYTES = 256 * 1024  # start of the file that decides its code page
PIECE = 256 * 1024
MAX_LINE = 64 * 1024  # characters: no paper is wider
MAX_COLUMNS = 500
MAX_TABLES = 20
HEADER_LINES = 4
LOOKED_AT = 5_000  # rows of a table its columns are found on
HEADLESS = 200  # lines a report without rules is judged by
RUN_OVER = 0.03  # of the rows may have something where a gap between two columns is
PARTED = 0.35  # of the rows may have something where only the header says that two columns part

_TOTAL_WORDS = (
    r"grand|sub|page|net|gross|group|day|daily|date|month(?:ly)?|party|bill|report|running|section|final|over ?all|item"
    r"|voucher|type|closing|cumulative"
)
_TOTAL = re.compile(
    rf"^\W*(?:(?:{_TOTAL_WORDS})(?:\s*wise)?[\s-]*)*totals?\b"
    r"|\btotals?\s*:?\s*$"
    r"|^\W*(?:carried|brought)\s+(?:over|forward|down)\b"
    r"|^\W*[cb]/[fdo]\b"
    r"|^\W*cont(?:inued|d|\.)",
    re.IGNORECASE,
)
_TOTAL_ONLY = re.compile(
    rf"\W*(?:(?:{_TOTAL_WORDS})(?:\s*wise)?[\s-]*)*totals?(?:[\W\d]|dr\b|cr\b)*", re.IGNORECASE
)
_PAGE_WORD = re.compile(r"^page\b", re.IGNORECASE)
_GLUED = re.compile(r"[^\W\d]\d[\d,]*\.\d\d$")  # "GOES ON120.00"
_NOTHING = frozenset({"-", "--", "nil", "n/a", "na", "n.a.", "*", "."})
_WORD = re.compile(r"\S")
_DECORATION = "<>-=*~. "
_FIGURES = frozenset({"number", "date", "year"})


# ------------------------------------------------------------------------------------------------------------ the paper
@dataclass
class Paper:
    """A report without its codes, on disk: a line of text each, with its number in the file and its page."""

    file: IO[str]
    pages: int = 1

    def add(self, number: int, page: int, text: str) -> None:
        self.file.write(f"{number} {page} {text}\n")
        self.pages = page

    def __iter__(self) -> Iterator[tuple[int, int, str]]:
        self.file.seek(0)
        for raw in self.file:
            number, page, text = raw[:-1].split(" ", 2)
            yield int(number), int(page), text


def code_page(plain: bytes, *, complete: bool) -> str:
    """What a report without a byte-order mark is written in. One that draws its boxes as DOS did says so."""
    if any(drawn in plain for drawn in (b"\xc4" * 8, b"\xcd" * 8)):
        return "cp437"
    return detect_encoding(plain, complete=complete)


def _pieces(source: ParseSource, encoding: str) -> Iterator[str]:
    """The report's text without its printer's codes. A wide encoding is made UTF-8 first: codes are bytes."""
    codes, wide = Codes(), encoding.startswith("utf-") and not encoding.startswith("utf-8")
    decoder = codecs.getincrementaldecoder("utf-8" if wide else encoding)(ERRORS)
    with source.path.open("rb") as raw:
        text = io.TextIOWrapper(raw, encoding=encoding, errors=ERRORS, newline="") if wide else None
        while piece := text.read(PIECE).encode() if text else raw.read(PIECE):
            yield decoder.decode(codes.feed(piece))
        yield decoder.decode(codes.feed(b"", final=True), True)


def lay_out(source: ParseSource, encoding: str, breaks: re.Pattern[str], paper: Paper) -> None:
    rest, number, page = "", 1, 1
    for piece in _pieces(source, encoding):
        rest, at = rest + piece, 0
        for end in breaks.finditer(rest):
            line = typed(rest[at : end.start()]).removeprefix("\ufeff")
            paper.add(number, page, "" if line.startswith("@PJL") else line)
            at = end.end()
            if end.group() == "\f":
                page += 1
            else:
                number += 1
        rest = rest[at:]
        if len(rest) > MAX_LINE:
            raise ParseError(CORRUPT_FILE, f"a line of the report is longer than {MAX_LINE:,} characters")
    if last := typed(rest):
        paper.add(number, page, last)


# ---------------------------------------------------------------------------------------------------------- the headers
@dataclass(frozen=True)
class Head:
    """A table's header as printed; no lines: the table has none, and begins at line ``first``."""

    lines: tuple[str, ...]
    under: str | None = None  # the rule below it, when it is in as many pieces as there are columns
    first: int = 0

    @property
    def cells(self) -> int:
        drawn = len(spans_of_rule(self.under)) if self.under else 0
        return max((len(spans(line)) for line in self.lines), default=drawn)


def _kind(cell: str) -> str:
    """What a cell of a header or a first row is. "No" is as often a number's short name as an answer."""
    kind = cell_kind(cell)
    return "text" if kind == "bool" else kind


def _is_figure(word: str) -> bool:
    """A date, or a number written as an amount is: what no header holds, however close to the next it stands."""
    kind = cell_kind(word)
    return kind == "date" or (
        kind == "number" and bool(re.search(r"\d[.,]\d", word)) and not word.endswith("%")
    )


def _names(line: str) -> bool:
    """Whether a line could be a header's: names, and nothing that is a value or says what it is ("Page : 1")."""
    found = [text for _, _, text in spans(line)]
    return bool(found) and all(
        _kind(text) in HEADER_KINDS
        and ":" not in text
        and not _PAGE_WORD.match(text)
        and not any(_is_figure(word) for word in text.split())
        for text in found
    )


def _as_head(block: Sequence[str], rule: str, *, ruled: bool) -> Head | None:
    """The header in the lines above a rule: the last of them that hold names. A title above them is none."""
    lines: list[str] = []
    for line in reversed(block[-HEADER_LINES:]):
        cells = spans(line)
        if not _names(line) or (not ruled and len(cells) < 2):
            break
        if lines and len(cells) == 1 and " " in cells[0][2].strip(_DECORATION):
            break
        lines.insert(0, line)
    head = Head(tuple(lines))
    pieces = spans_of_rule(rule)
    parted = len(pieces) >= max(2, head.cells) and sum(map(len, map(str.split, lines))) >= len(pieces)
    return Head(head.lines, rule if parted else None) if parted or head.cells >= 2 else None


def _says_what(line: str) -> bool:
    """Whether a line names its value itself ("Page : 1", "From: 01/04/2025"): no table's row or header does."""
    return any(re.search(r":(\s|$)", text) or _PAGE_WORD.match(text) for _, _, text in spans(line))


def _is_data(line: str) -> bool:
    """Whether something on a line is no name: a value, or a code."""
    return _holds_value(line) or any(_kind(text) == "code" for _, _, text in spans(line))


def _holds_value(line: str) -> bool:
    return any(_kind(text) in VALUE_KINDS for _, _, text in spans(line)) or any(map(_is_figure, line.split()))


@dataclass
class Headers:
    """What the second pass finds: the tables' headers, and the lines that stand on every page."""

    heads: list[Head] = field(default_factory=list)
    asides: frozenset[str] = frozenset()


def find_headers(paper: Paper) -> Headers:
    found: dict[tuple[str, ...], Head] = {}
    times: Counter[tuple[str, ...]] = Counter()
    above: list[str] = []  # the lines before the first header
    again: Counter[str] = Counter()
    block: list[str] = []
    ruled, on, page_now = False, None, 1
    rank = (False, 0)
    after = 0  # lines of text since the header that waits for its first row
    weak = False  # whether that header is but two names over a rule: then its first row comes at once

    def settle(head: Head) -> None:
        if not found:
            first = above.index(head.lines[0]) if head.lines[0] in above else len(above)
            del above[first:]
        found.setdefault(head.lines, head)
        times[head.lines] += 1

    for _, page, text in paper:
        if page != page_now:
            page_now, block, ruled = page, [], False
        if not text:
            if block:
                block, ruled = [], False
            continue
        if is_rule(text):
            ruled &= (
                len(block) <= HEADER_LINES
            )  # more are rows, or the head of a page below the last one's foot
            head = _as_head(block, text, ruled=ruled)
            known = head is not None and (ruled or not found or head.lines in found)
            if head is not None and known and (on is None or (ruled, head.cells) > rank):
                on, rank, after = head, (ruled, head.cells), 0
                weak = not ruled and head.under is None and head.cells < 3
            block, ruled = [], True
            continue
        block.append(text)
        if len(again) < 100 and not found:
            again[digits_aside(text)] += 0
        if (aside := digits_aside(text)) in again:
            again[aside] += 1
        if not found:
            above.append(text)
        if on is None:
            continue
        after += 1
        value = _holds_value(text) or (weak and _is_data(text))
        if weak and len(spans(text)) >= 2 and after > 1 and not value:
            on = None
            continue
        if _is_total(text) and found and on.lines not in found:
            on = None  # what stands right above a total are rows
            continue
        if not value and len(block) <= HEADER_LINES:
            continue  # rows, or another header's lines: the next rule tells
        if not found or on.lines in found or (value and on.cells >= 3 and len(spans(text)) >= 2):
            settle(on)
        on = None
    if on is not None and after and not found:
        settle(on)
    heads = _shortened(list(found.values()))
    if not heads:
        return _without_rules(paper)
    # What stands above the first header is the page's own when it comes again, or when no header does. Else it is a
    # group's heading, as each group has its own.
    alone = times[next(iter(found))] == 1
    asides = {digits_aside(line) for line in above}
    return Headers(heads[:MAX_TABLES], frozenset(a for a in asides if alone or again[a] > 1))


def _shortened(heads: list[Head]) -> list[Head]:
    """Headers that end alike are one: a group's name above it does not make it another."""
    out: dict[str, Head] = {}
    for head in heads:
        same = out.get(head.lines[-1])
        if same is None:
            out[head.lines[-1]] = head
            continue
        common = 0
        for a, b in zip(reversed(same.lines), reversed(head.lines), strict=False):
            if a != b:
                break
            common += 1
        out[head.lines[-1]] = Head(same.lines[-common:], same.under)
    return list(out.values())


def _without_rules(paper: Paper) -> Headers:
    """A report that draws no rules: its header is the line of names right above the first row."""
    lines: list[tuple[int, str]] = []
    above: list[str] = []
    for number, _, text in paper:
        if text and not is_rule(text):
            above.append(text)
            if len(spans(text)) >= 2:
                lines.append((number, text))
                if len(lines) == HEADLESS:
                    break
    if not lines:
        return Headers()
    usual = sorted(len(spans(text)) for _, text in lines)[len(lines) // 2]
    full = [i for i, (_, text) in enumerate(lines) if 2 * len(spans(text)) >= usual and not _says_what(text)]
    row = next((i for i in full if _is_data(lines[i][1])), len(lines))
    top = row  # the first rows may hold no value either: the header is the topmost line of names right above
    while top > 0 and (_names(lines[top - 1][1]) and not _is_data(lines[top - 1][1])):
        if top < row and lines[top][0] - lines[top - 1][0] > 1:
            break
        top -= 1
    named = top < row
    number, text = lines[top if top < len(lines) else 0]
    before = above[: above.index(text)]
    head = Head((text,)) if named else Head((), first=number)
    return Headers([head], frozenset(digits_aside(line) for line in before))


# ---------------------------------------------------------------------------------------------------------- the columns
Gap = tuple[int, int]


def _taken(rows: Sequence[str], width: int) -> list[int]:
    """How many of the rows have something at each place across the paper."""
    steps = [0] * (width + 1)
    for row in rows:
        for word in re.finditer(r"\S+", row):
            steps[word.start()] += 1
            steps[word.end()] -= 1
    out, now = [], 0
    for step in steps[:width]:
        now += step
        out.append(now)
    return out


def _runs(flags: Sequence[bool]) -> list[Gap]:
    out: list[Gap] = []
    start: int | None = None
    for at, flag in enumerate([*flags, False]):
        if flag and start is None:
            start = at
        elif not flag and start is not None:
            out.append((start, at))
            start = None
    return out


def _overlap(a: Gap, b: Gap) -> int:
    return min(a[1], b[1]) - max(a[0], b[0])


def _blank(line: str, bars: frozenset[int]) -> str:
    """The line without the bars between its columns."""
    if not any(at < len(line) and line[at] in BARS for at in bars):
        return line
    return "".join(" " if at in bars and char in BARS else char for at, char in enumerate(line)).rstrip()


@dataclass
class Columns:
    """Where each column of a table is on the paper (``zones``), what the header calls it, and what it holds."""

    zones: list[Gap]
    bars: frozenset[int] = frozenset()
    names: list[str | None] = field(default_factory=list)
    kinds: list[str] = field(default_factory=list)  # what nearly all its values are, or ""
    begins: list[int | None] = field(default_factory=list)  # where its values begin, when they begin alike
    steady: list[bool] = field(default_factory=list)  # whether nearly every row has something in it
    full: int = 0  # how many rows fill the first column
    mixed: bool = False  # whether some of them hold names in some rows and figures in others
    wraps: bool = False  # whether a text in the first column may go on in the next line

    @property
    def gaps(self) -> list[Gap]:
        return [(left[1], right[0]) for left, right in pairwise(self.zones)]

    # ------------------------------------------------------------------------------------------------- finding them
    @classmethod
    def found(cls, head: Head, rows: Sequence[str]) -> Columns:
        rows = rows or list(head.lines)
        width = max(widest(rows), widest(head.lines), len(head.under or ""))
        barred = Counter(at for row in rows for at, char in enumerate(row) if char in BARS)
        bars = frozenset(at for at, n in barred.items() if len(rows) >= 2 and n >= 0.9 * len(rows))
        rows = [_blank(row, bars) for row in rows]
        lines = [_blank(line, bars) for line in head.lines]
        solid = [r for r in rows if len(spans(r)) >= max(2, math.ceil(head.cells / 2)) and _holds_value(r)]
        clear = solid if len(solid) >= 0.3 * len(rows) else rows
        taken = _taken(clear, width)
        if head.under is not None:
            zones = spans_of_rule(head.under)
        else:
            zones = _runs([n > RUN_OVER * len(clear) for n in taken])
            zones = _borne(_with_empty(zones, lines), lines, clear)
            zones = _joined(zones, lines, clear, bars)
            zones = _parted(zones, lines, taken, len(clear))
        columns = cls(zones or [(0, width)], bars)
        columns.names = _named(columns.zones, lines)
        columns._look(clear, rows)
        return columns

    def _look(self, rows: Sequence[str], every: Sequence[str]) -> None:
        """What the columns hold, as the rows cut plainly show it, and which of them nearly every row fills."""
        count = len(self.zones)
        whole = [cells for row in every if (cells := self.cut(row)) and 2 * sum(map(bool, cells)) >= count]
        self.steady = [sum(bool(row[i]) for row in whole) >= 0.75 * len(whole) for i in range(count)]
        self.kinds, self.begins = [""] * count, [None] * count
        kinds: list[Counter[str]] = [Counter() for _ in range(count)]
        begins: list[Counter[int]] = [Counter() for _ in range(count)]
        for row in rows:
            cells = self.cut(row)
            if cells is None:
                continue
            self.full += self._is_full(cells)
            for i, cell in enumerate(cells):
                if cell is not None and cell.lower() not in _NOTHING:
                    kinds[i][cell_kind(cell)] += 1
                    start = self.zones[i][0]
                    begins[i][start + len(row[start:]) - len(row[start:].lstrip())] += 1
        for i in range(count):
            if held := sum(kinds[i].values()):
                figures = sum(n for kind, n in kinds[i].items() if kind in _FIGURES)
                self.mixed |= held >= 6 and 0.25 * held <= figures <= 0.75 * held
                kind, n = kinds[i].most_common(1)[0]
                self.kinds[i] = kind if n >= 0.8 * held or (n > 1 and held - n == 1) else ""
                at, n = begins[i].most_common(1)[0]
                self.begins[i] = at if n >= 0.8 * held else None

    # -------------------------------------------------------------------------------------------------- cutting a line
    def cut(self, line: str) -> list[str | None] | None:
        """The line's cells, or None when it cannot be told where one ends and the next begins."""
        line = _blank(line, self.bars)
        edges: list[int] = [0]
        for i, (a, b) in enumerate(self.gaps):
            edge = b if edges[-1] >= b else self._edge(line, max(a, edges[-1]), b, i, edges[-1])
            if edge is None:
                return None
            edges.append(max(edge, edges[-1]))
        edges.append(max(len(line), edges[-1]))
        cells = [line[a:b].strip() or None for a, b in pairwise(edges)]
        if not self.kinds:
            return cells
        for i in range(1, len(cells)):
            self._run_on(line, cells, i, edges[i])
        return None if self._torn(cells) else cells

    def _edge(self, line: str, a: int, b: int, i: int, begun: int) -> int | None:
        gap = line[a:b].ljust(b - a)
        if gap.isspace() or not gap:
            return b
        if " " in gap:
            if gap[0] != " ":  # from the left: up to where it ends
                return a + gap.index(" ")
            return b if gap[-1] == " " else a + gap.rindex(" ") + 1
        first, last = line.rfind(" ", 0, a) + 1, line.find(" ", b)
        last = len(line) if last < 0 else last
        word, right = line[first:last], self.kinds[i + 1] if self.kinds else ""
        if first >= b or last <= a:
            return b
        if cell_kind(word) in _FIGURES:  # a figure belongs where it ends
            return first if last > b and first >= begun else last
        if last <= b:
            return last
        if first >= a:
            return first
        if right in _FIGURES and re.search(r"\d$", word):
            return None  # a text cut short by the figure after it: which is which?
        for more in re.finditer(r" (\S+)", line[last:]):  # and a text where it begins, with what follows
            if line[last : last + 1] != " " or line[last : last + 2] == "  ":
                break
            if right in _FIGURES and cell_kind(more.group(1)) == right:
                break
            if self.begins and last + 1 == self.begins[i + 1]:
                break
            last += more.end() - more.start()
        return last

    def _run_on(self, line: str, cells: list[str | None], i: int, edge: int) -> None:
        """A text whose next word fell into the next column: it is one space from it, and is not what stands there."""
        left = next((j for j in range(i - 1, -1, -1) if cells[j] is not None), None)
        cell = cells[i]
        if cell is None or left is None or self.kinds[left] in _FIGURES:
            return
        begin = next(_WORD.finditer(line, edge)).start()
        if begin < 2 or line[begin - 1] != " " or line[begin - 2] == " ":
            return
        kind, rest, start = self.kinds[i], "", self.begins[i]
        if kind in _FIGURES:
            if self._fits(cell, kind):
                return
            words = cell.split()
            n = next((n for n in range(1, len(words)) if self._fits(" ".join(words[n:]), kind)), len(words))
            cell, rest = " ".join(words[:n]), " ".join(words[n:])
        elif start is None or start == begin:
            return
        elif begin < start < begin + len(cell) and line[start - 1] == " " != line[start]:
            cell, rest = line[begin:start].strip(), cell[start - begin :]
        else:
            cell, _, rest = cell.partition("  ")
        cells[left], cells[i] = f"{cells[left]} {cell}", rest.strip() or None

    def _torn(self, cells: Sequence[str | None]) -> bool:
        """Whether a figure is left in a text before its column: then the line was not cut where it should be."""
        empty = ""  # what the next figure's column holds, when nothing is in it
        for text, kind in zip(reversed(cells), reversed(self.kinds), strict=True):
            if kind in _FIGURES:
                empty = kind if text is None else empty
            elif text is not None and empty:
                last = text.rsplit("  ", 1)[1].strip() if "  " in text else ""
                if _GLUED.search(text) or (last and self._fits(last, empty)):
                    return True
        return False

    # ------------------------------------------------------------------------------------------------ judging its cells
    @staticmethod
    def _fits(cell: str, kind: str) -> bool:
        found = cell_kind(cell)
        return found == kind or {found, kind} <= {"number", "year"} or cell.lower() in _NOTHING

    def is_row(self, cells: Sequence[str | None]) -> bool:
        """At least half the columns, most of them holding what the column holds; or fewer, each of them a value of
        its column's kind."""
        filled = [i for i, cell in enumerate(cells) if cell is not None]
        strict = [i for i in filled if self.kinds[i] in _FIGURES]
        astray = sum(not self._fits(cells[i] or "", self.kinds[i]) for i in strict)
        need = max(min(2, len(cells)), math.ceil(len(cells) / 2))
        if len(filled) >= need:
            return 2 * astray <= len(strict)
        return len(filled) >= 2 and bool(strict) and not astray

    def is_more(self, cells: Sequence[str | None], row: Sequence[str | None]) -> bool:
        """Whether a line goes on with the row above: texts only, under texts of its own that had no room for them, and
        not in the first column unless that one was full."""
        filled = [i for i, cell in enumerate(cells) if cell is not None]
        if not filled or any(self.kinds[i] in _FIGURES | {"code"} or row[i] is None for i in filled):
            return False
        if len(filled) == 1:  # a remark below a name needs no reason
            return filled[0] > 0 or (self.wraps and self._is_full(row))
        if filled[0] == 0 and not self.wraps:
            return False
        missing = any(steady and cell is None for steady, cell in zip(self.steady, cells, strict=True))
        return missing and all(self._had_no_room(i, row[i] or "", cells[i] or "") for i in filled)

    def _had_no_room(self, i: int, text: str, more: str) -> bool:
        return len(text) + 1 + len(more.split()[0]) > self.zones[i][1] - self.zones[i][0]

    def _is_full(self, row: Sequence[str | None]) -> bool:
        width = self.zones[0][1] - self.zones[0][0]
        return width >= 12 and len(row[0] or "") >= 0.9 * width

    def look_below(self, rows: Sequence[str], headings: bool) -> None:
        """Whether lines of one text right below these rows go on with their first column, which is then full each
        time; else they are the headings of the rows that follow, as this report may have them elsewhere."""
        cut = [self.cut(row) for row in rows]
        full = all(row is not None and self._is_full(row) for row in cut)
        self.wraps = full and len(rows) >= (max(3, self.full / 3) if headings else 1)


def _borne(zones: list[Gap], lines: Sequence[str], rows: Sequence[str]) -> list[Gap]:
    """The zones, less those without a name where only a row or two have something: such a row was pushed aside."""
    if not lines:
        return zones
    named = _places(lines)
    few = max(1, 0.1 * len(rows))
    return [
        zone
        for zone in zones
        if any(_overlap(place, zone) > 0 for place in named)
        or sum(bool(row[slice(*zone)].strip()) for row in rows) > few
    ]


def _with_empty(zones: list[Gap], lines: Sequence[str]) -> list[Gap]:
    """A column that no row fills has a name and a place all the same."""
    out = list(zones)
    for line in lines:
        cells = spans(line)
        for s, e, text in cells:
            if not text.strip(_DECORATION) or any(_overlap((s, e), z) > 0 for z in out):
                continue
            near = min(out, key=lambda z: -_overlap((s, e), z), default=None)
            if near is None or any(_overlap((a, b), near) > 0 for a, b, _ in cells if (a, b) != (s, e)):
                out = sorted([*out, (s, e)])
    return out


def _joined(zones: list[Gap], lines: Sequence[str], rows: Sequence[str], bars: frozenset[int]) -> list[Gap]:
    """The zones, less the gaps of one place that are only the space between two words."""
    out: list[Gap] = []
    for zone in zones:
        if not out:
            out.append(zone)
            continue
        a, b = out[-1][1], zone[0]
        if b - a >= 2 or any(a <= at < b for at in bars) or _parts(out[-1], zone, lines, rows):
            out.append(zone)
        else:
            out[-1] = (out[-1][0], zone[1])
    return out


def _parts(left: Gap, right: Gap, lines: Sequence[str], rows: Sequence[str]) -> bool:
    """Whether one empty place is between two columns: the header has a word for each, and there are rows enough to say
    so, or the two hold different things. "INV 0012", "12 JAN" and "98765 43210" are one value: a word that is always
    the same, or two of a kind that always fill their places."""
    at = left[1]
    pairs = [(row[slice(*left)].strip(), row[slice(*right)].strip()) for row in rows[:HEADLESS]]
    both = [(a, b) for a, b in pairs if a and b]

    def kinds(side: int) -> set[str]:
        found = Counter(cell_kind(pair[side]) for pair in pairs if pair[side])
        return {kind for kind, _ in found.most_common(1)}

    full = all(len(a) == left[1] - left[0] and len(b) == right[1] - right[0] for a, b in both)
    alike = kinds(0) == kinds(1) or all(cell_kind(f"{a} {b}") == "date" for a, b in both)
    always = len({a for a, _ in both}) == 1 and kinds(0).isdisjoint(_FIGURES)
    if len(both) > 1 and (always or (full and alike)):
        return False
    if lines and not any(
        line[at : at + 1] in ("", " ") and line[left[0] : at].strip() and line[at + 1 : right[1]].strip()
        for line in lines
    ):
        return False
    return len(rows) >= (5 if lines else 8) or kinds(0).isdisjoint(kinds(1))


def _parted(zones: list[Gap], lines: Sequence[str], taken: Sequence[int], rows: int) -> list[Gap]:
    """Two names that the header keeps apart over one zone: some row ran over the gap between them. It is where the
    fewest did."""
    if not lines:
        return zones
    main = max(lines, key=lambda line: len(spans(line)))
    out: list[Gap] = []
    for zone in zones:
        own = [(s, e) for s, e, _ in spans(main) if _overlap((s, e), zone) > 0]
        for (_, end), (start, _) in pairwise(own):
            places = range(max(zone[0] + 1, end - 1), min(zone[1] - 1, start + 1))
            if start - end < 2 or not places:
                continue
            middle = (end + start) / 2
            at = min(places, key=lambda p: (taken[p], abs(p - middle)))
            if taken[at] <= PARTED * rows:
                out.append((zone[0], at))
                zone = (at + 1, zone[1])
        out.append(zone)
    return out


def _named(zones: Sequence[Gap], lines: Sequence[str]) -> list[str | None]:
    """Each column's words in the header, from the top line down."""
    words: list[list[str]] = [[] for _ in zones]
    for n, line in enumerate(lines):
        cells = spans(line)
        for s, e, text in cells:
            over = [i for i, z in enumerate(zones) if _overlap((s, e), z) > 0]
            if len(over) > 1:
                parts = [(s + m.start(), s + m.end(), m.group()) for m in re.finditer(r"\S+", text)]
                each: dict[int, list[str]] = {}
                for part in parts:
                    each.setdefault(_nearest(part, zones), []).append(part[2])
                below = [i for i in over if any(_overlap(z, zones[i]) > 0 for z in _places(lines[n + 1 :]))]
                name = text.strip(_DECORATION)
                if len(below) > 1 and len(name.split()) < len(over) and name:
                    for i in below:
                        words[i].append(name)
                elif len(each) == len(over):
                    for i, own in each.items():
                        words[i].append(" ".join(own))
                else:
                    best = max(over, key=lambda i: _overlap((s, e), zones[i]))
                    words[best].append(name or text)
            elif name := text.strip(_DECORATION) or "":
                words[over[0] if over else _nearest((s, e, text), zones)].append(name)
    return [" ".join(own) or None for own in words]


def _places(lines: Sequence[str]) -> list[Gap]:
    return [(s, e) for line in lines for s, e, _ in spans(line)]


def _nearest(span: Span, zones: Sequence[Gap]) -> int:
    return max(range(len(zones)), key=lambda i: _overlap((span[0], span[1]), zones[i]))


# ------------------------------------------------------------------------------------------------------------ the lines
RULE, BREAK, HEAD, ASIDE, TEXT = "rule", "page", "head", "aside", "text"
Event = tuple[str, int, int, str, int]  # what it is, its line, its page, its text, and the header's table


def read(paper: Paper, headers: Headers) -> Iterator[Event]:
    """The report's lines, each said to be what it can be told to be on its own."""
    begins = {head.lines[0]: i for i, head in enumerate(headers.heads) if head.lines}
    headless = next((h.first for h in headers.heads if not h.lines), None)
    lines, ahead = iter(paper), deque[tuple[int, int, str]]()
    now = 1
    while True:
        while len(ahead) < HEADER_LINES and (line := next(lines, None)) is not None:
            ahead.append(line)
        if not ahead:
            return
        number, page, text = ahead.popleft()
        if page != now:
            now = page
            yield BREAK, number, page, "", -1
        if headless is not None and number >= headless:
            yield HEAD, number, page, "", 0
            headless = None
        table = begins.get(text, -1)
        if table >= 0:
            rest = headers.heads[table].lines[1:]
            if tuple(line for _, _, line in list(ahead)[: len(rest)]) == rest:
                yield HEAD, number, page, text, table
                for _ in rest:
                    number, page, text = ahead.popleft()
                    yield HEAD, number, page, text, table
                continue
        if not text or is_rule(text):
            yield RULE, number, page, text, -1
        elif digits_aside(text) in headers.asides:
            yield ASIDE, number, page, text, -1
        else:
            yield TEXT, number, page, text, -1


def _is_total(line: str) -> bool:
    found = spans(line)
    return bool(found) and bool(_TOTAL.search(found[0][2]))


def measure(paper: Paper, headers: Headers) -> list[Columns]:
    """Each table's columns, from its first rows."""
    rows: list[list[str]] = [[] for _ in headers.heads]
    close: list[int] = [0] * len(headers.heads)  # how many of them have but one space between any two columns
    below: list[list[str]] = [[] for _ in headers.heads]  # the rows right above a line of one text
    headed = [False] * len(headers.heads)  # whether such lines stand elsewhere too, above rows
    table, last, alone = -1, "", False
    for what, _, _, text, head in read(paper, headers):
        row, last, lone, alone = last, "", alone, False
        if what == HEAD:
            table = head
        elif what == TEXT and table >= 0 and len(rows[table]) < LOOKED_AT and not _is_total(text):
            found = spans(text)
            near = len(found) == 1 and len(text.split()) > 2 and _holds_value(text) and not _says_what(text)
            if len(found) >= 2 or near:
                rows[table].append(text)
                close[table] += near
                headed[table] |= lone
                last = text
            elif not row:
                alone = not _holds_value(text)
            elif found and found[0][0] == spans(row)[0][0]:
                below[table].append(row)
    for table, few in enumerate(close):
        if 2 * few < len(rows[table]):  # they are not how this table is printed, but remarks
            rows[table] = [row for row in rows[table] if len(spans(row)) >= 2]
    out = [Columns.found(head, own) for head, own in zip(headers.heads, rows, strict=True)]
    for columns, above, headings in zip(out, below, headed, strict=True):
        columns.look_below(above, headings)
    return out


def amount(cell: str | None) -> Decimal | None:
    if cell is None or cell_kind(cell) not in ("number", "year"):
        return None
    try:
        size = Decimal(re.sub(r"[^\d.]", "", cell))
    except InvalidOperation:
        return None
    return -size if cell.lstrip().startswith(("-", "(")) else size


class Sums:
    """What the rows of a table come to: since the last total or heading, and from its beginning."""

    def __init__(self, columns: int) -> None:
        self.rows = self.all_rows = 0
        self.here = [Decimal(0)] * columns
        self.all = [Decimal(0)] * columns

    def begin(self) -> None:
        self.rows, self.here = 0, [Decimal(0)] * len(self.here)

    def add(self, cells: Sequence[str | None]) -> None:
        self.rows, self.all_rows = self.rows + 1, self.all_rows + 1
        for i, cell in enumerate(cells):
            if (value := amount(cell)) is not None:
                self.here[i] += value
                self.all[i] += value

    def match(self, cells: Sequence[str | None], waiting: Sequence[str | None] | None, rows: int) -> bool:
        """Whether half a line's figures or more are such sums, of ``rows`` rows or more. ``waiting``: a row not added
        yet."""
        more = 1 if waiting is not None else 0
        figures = summed = 0
        for i, cell in enumerate(cells):
            value = amount(cell)
            if not value:
                continue
            last = (amount(waiting[i]) if waiting is not None else None) or Decimal(0)
            here = self.rows + more >= rows and value == self.here[i] + last
            figures += 1
            summed += here or (self.all_rows + more >= rows and value == self.all[i] + last)
        return 0 < figures <= 2 * summed


@dataclass
class _Row:
    number: int
    page: int
    section: str | None
    cells: list[str | None]


class Reader:
    """The last pass: every line is a row of a table, part of one, a heading, or set aside with the reason."""

    def __init__(
        self, headers: Headers, columns: Sequence[Columns], tables: Sequence[IO[str]], aside: IO[str]
    ) -> None:
        self.headers, self.columns, self.tables, self.aside = headers, columns, tables, aside
        self.rows, self.sections = [0] * len(tables), [False] * len(tables)
        self.first = [0] * len(tables)  # the line each table's header is on
        self.set_aside: Counter[str] = Counter()
        self.table = -1
        self.row: _Row | None = None  # the last one, which the next line may go on with
        self.headings: list[tuple[int, int, str, str]] = []  # and what each is when no row comes after it
        self.section: str | None = None
        self.sums: Sums = Sums(0)
        self.after = ""  # what the line before was
        self.unnamed = False  # whether this report has totals that do not say so

    def read(self, paper: Paper) -> None:
        for what, number, page, text, table in read(paper, self.headers):
            if what == TEXT:
                self.after = self._text(number, page, text)
                continue
            self._end_row()
            if what != RULE:
                self.after = what
            elif self.after != HEAD:  # a header's own rule says nothing of the line below it
                self.after = RULE if text else ""
            if what == HEAD:
                self._head(number, page, text, table)
            elif what == ASIDE:
                self._away(PREAMBLE, number, page, text)
            elif what == BREAK:
                self._no_headings()  # what stood at the foot of the page
        self._end_row()
        self._no_headings()

    def _head(self, number: int, page: int, text: str, table: int) -> None:
        if self.table != table:
            self.section = None
            self.sums = Sums(len(self.columns[table].zones))
        self.table = table
        if not self.first[table]:
            self.first[table] = number
        elif text and number >= self.first[table] + len(self.headers.heads[table].lines):  # a later page's
            self._away(REPEATED_HEADER, number, page, text)

    def _text(self, number: int, page: int, text: str) -> str:
        """Places one line, and says what it was."""
        if self.table < 0:
            self.headings.append((number, page, text, PREAMBLE))
            return NOTE
        columns = self.columns[self.table]
        cells = columns.cut(text)
        if self._totals(columns, cells, text):
            self._end_row()
            self._away(TOTAL, number, page, text)
            self.sums.begin()
            return TOTAL
        if cells is None:
            self._end_row()
            self._away(MISALIGNED, number, page, text)
            return MISALIGNED
        if self.row is not None and columns.is_more(cells, self.row.cells):
            self.row.cells = [
                f"{a} {b}" if a and b else a for a, b in zip(self.row.cells, cells, strict=True)
            ]
            return TEXT
        self._end_row()
        if columns.is_row(cells):
            if self.headings:
                *others, (_, _, heading, _) = self.headings
                self.headings = others
                self._no_headings()
                self.section = "  ".join(said for _, _, said in spans(heading))
                self.sums.begin()
            self.row = _Row(number, page, self.section, cells)
            return TEXT
        if (len(spans(text)) <= 2 and not _holds_value(text)) or ":" in text:
            self.headings.append((number, page, text, NOTE))
        else:
            self._away(NOTE, number, page, text)
        return NOTE

    def _totals(self, columns: Columns, cells: Sequence[str | None] | None, text: str) -> bool:
        """Whether a line is a total. One that says so in so many words is; "Total Gas Service" is a customer when it
        stands among the rows as they do. One that says nothing, figures alone, is one when it comes under a rule or is
        the sum of the rows above it."""
        if _is_total(text):
            if cells is None or cells[0] is None or _TOTAL_ONLY.fullmatch(spans(text)[0][2]):
                return True
            filled = sum(cell is not None for cell in cells)
            as_rows = self.after == TEXT or (len(cells) > 2 and filled >= 0.75 * len(cells))
            return not as_rows or not columns.is_row(cells) or self._summed(cells, rows=2)
        if cells is None or cells[0] is not None or all(kind in _FIGURES for kind in columns.kinds):
            return False
        if any(cell is not None and cell_kind(cell) not in ("number", "year") for cell in cells):
            return False
        if self.after == RULE:
            return self.sums.rows > 0
        found = self._summed(cells, rows=1 if self.unnamed else 2)
        self.unnamed |= found
        return found

    def _summed(self, cells: Sequence[str | None], *, rows: int) -> bool:
        waiting = self.row.cells if self.row is not None else None
        return self.sums.match(cells, waiting, rows)

    def _end_row(self) -> None:
        if self.row is None:
            return
        row, self.row = self.row, None
        self.rows[self.table] += 1
        self.sections[self.table] |= row.section is not None
        self.sums.add(row.cells)
        self.tables[self.table].write(
            json.dumps([row.number, row.page, row.section, row.cells], ensure_ascii=False) + "\n"
        )

    def _no_headings(self) -> None:
        """Headings that no row came after."""
        for number, page, text, reason in self.headings:
            self._away(reason, number, page, text)
        self.headings = []

    def _away(self, reason: str, number: int, page: int, text: str) -> None:
        self.set_aside[reason] += 1
        self.aside.write(json.dumps([number, page, reason, text.strip()], ensure_ascii=False) + "\n")


# ----------------------------------------------------------------------------------------------------------- the parser
_WHY = {
    PREAMBLE: ("line of the page's head or title", "lines of the page's head or title"),
    REPEATED_HEADER: ("repeated header line", "repeated header lines"),
    TOTAL: ("total", "totals"),
    NOTE: ("line that is no row", "lines that are no rows"),
    MISALIGNED: ("row whose columns run into each other", "rows whose columns run into each other"),
}


def _warnings(set_aside: Counter[str]) -> list[str]:
    return [
        f"{set_aside[reason]} {one if set_aside[reason] == 1 else many} moved to the quarantine table"
        for reason, (one, many) in _WHY.items()
        if set_aside[reason]
    ]


@dataclass
class PrintedParser:
    name: str = "printed"
    version: str = "1"
    formats: frozenset[str] = frozenset({"printed"})
    max_columns: int = MAX_COLUMNS

    def detect(self, sniff: SniffResult) -> float:
        return 0.9 if sniff.format in self.formats else 0.0

    def parse(self, source: ParseSource) -> Iterator[ExtractedTable]:
        with source.path.open("rb") as raw:
            sample, _ = without_codes(raw.read(SAMPLE_BYTES))
            complete = not raw.read(1)
        encoding = source.sniff.encoding or code_page(sample, complete=complete)
        breaks = re.compile("[\n\f\x0b]" if b"\n" in sample else "[\r\f]")
        folder = source.path.parent

        def spill() -> IO[str]:
            return tempfile.TemporaryFile("w+", encoding="utf-8", newline="\n", dir=folder)

        reset_undecodable()
        with spill() as file, spill() as aside:
            paper = Paper(file)
            lay_out(source, encoding, breaks, paper)
            unread = undecodable_warning(encoding)
            headers = find_headers(paper)
            columns = measure(paper, headers)
            if any(len(c.zones) > self.max_columns for c in columns):
                raise ParseError(TOO_MANY_COLUMNS, f"at most {self.max_columns} columns are supported")
            tables = [spill() for _ in columns]
            try:
                reader = Reader(headers, columns, tables, aside)
                reader.read(paper)
                warnings = [*_warnings(reader.set_aside), *([unread] if unread else [])]
                yield from self._tables(reader, encoding, paper.pages, warnings)
            finally:
                for table in tables:
                    table.close()

    def _tables(
        self, reader: Reader, encoding: str, pages: int, warnings: list[str]
    ) -> Iterator[ExtractedTable]:
        held = [i for i, rows in enumerate(reader.rows) if rows]
        if not held:
            raise ParseError(NO_TABLES_FOUND, "the report holds no rows of a table")
        for n, i in enumerate(held, start=1):
            columns, head = reader.columns[i], reader.headers.heads[i]
            names: list[str | None] = [*columns.names]
            told = [*warnings] if n == 1 else []
            if not head.lines:
                told.insert(0, "no header found; columns are numbered")
            if columns.mixed and len(head.lines) > 1:
                told.append(
                    "a record seems to be printed over several lines: a column holds more than one thing"
                )
            sections = reader.sections[i]
            meta = TableMeta(
                TABLE if n == 1 else f"{TABLE} {n}",
                {
                    "encoding": encoding,
                    "pages": pages,
                    "header_line" if head.lines else "first_line": reader.first[i],
                    "columns": ",".join(f"{a + 1}-{b}" for a, b in columns.zones),
                },
                normalise_columns([*names, *([SECTION] if sections else [])]),
                [*names, *([None] if sections else [])],
                told,
            )
            yield ExtractedTable(
                meta, record_batches(meta.columns, _rows(reader.tables[i], sections=sections))
            )
        if reader.set_aside:
            locator: dict[str, LocatorValue] = {"encoding": encoding, "quarantine_of": TABLE}
            meta = TableMeta.from_headers(QUARANTINE, locator, QUARANTINE_HEADERS)
            yield ExtractedTable(meta, record_batches(meta.columns, _aside(reader.aside)))


def _rows(file: IO[str], *, sections: bool) -> Iterator[tuple[Sequence[str | None], str]]:
    file.seek(0)
    for raw in file:
        number, page, section, cells = json.loads(raw)
        yield [*cells, section] if sections else cells, row_locator(page=page, line=number)


def _aside(file: IO[str]) -> Iterator[tuple[Sequence[str | None], str]]:
    file.seek(0)
    for raw in file:
        number, page, reason, text = json.loads(raw)
        yield [reason, text], row_locator(page=page, line=number)

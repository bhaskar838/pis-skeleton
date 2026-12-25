"""What a program sent to a printer, as lines of text (P5-T5d, ADR-0168 §7).

Software that can only print writes to a file what it would have sent: text laid out in columns with spaces, with the
printer's own codes among it (Epson ESC/P and what copied it, HP PCL and PJL, a terminal's), lines typed twice to make
them bold, and a form feed between pages. ``Codes`` takes the codes out, ``typed`` puts overtyped lines together, and
``looks_printed`` tells such a file from other text; the parser (``formats.printed``) reads its tables.

Pure Python, and used by the sniffer too: nothing here reads a file.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable

ESC = 0x1B
GRAPHIC_LIMIT = 1 << 20  # bytes of a picture in one code; more is no picture

# How many bytes follow each ESC/P command. The rest take none, or are of the kinds below.
_ONE = frozenset(b"! -/3AIJNQRSUWaijklpqrstwxz+\x19%V")
_TWO = frozenset(b"$\\cef?")
_THREE = frozenset(b"X:")
_LISTS = frozenset(b"BD")  # tab stops, up to a NUL
_PICTURES = frozenset(b"KLYZ")  # nL nH, then so many bytes
_PLAIN = frozenset(b"@012456789;<=>EFGHMOPT#g\x0e\x0f")
_PCL = re.compile(rb"\x1b[&()*](?:[a-z](?=[-+.0-9])|(?=[0-9]))[-+.0-9a-z]*[@-Z]")
_PCL_DATA = re.compile(rb"(\d{1,7})W$")
_TERMINAL = re.compile(rb"\x1b\[[0-9;?]*[A-Za-z]")
_PJL = b"\x1b%-12345X"
# Single control bytes a printer acts on, and those no text needs. Tab, line feed, vertical tab, form feed, return and
# backspace stay: they say where the text goes.
_DROPPED = bytes(b for b in [*range(0x20), 0x7F] if b not in (0x08, 0x09, 0x0A, 0x0B, 0x0C, 0x0D, ESC))
_PRINTING = re.compile(rb"\x1b(?:[^\[]|\[[@K])|[\x0f\x12\x0e]")
_LONGEST = 64  # bytes a code without data may have
_JUDGED = 512  # bytes of a picture that show whether it is one


def _code_end(data: bytes, at: int, final: bool) -> int:
    """Where the code that begins at ``at`` (an ESC) ends. Past the end of ``data``: more of it is needed, which a
    file's last piece (``final``) does not get."""
    if at + 1 >= len(data):
        return at + 2
    command = data[at + 1]
    if command in b"&()*%[":
        if data.startswith(_PJL, at):
            return at + len(_PJL)
        if command == ord("%") and _PJL.startswith(data[at : at + len(_PJL)]):
            return at + len(_PJL)
        more = not final and len(data) - at < _LONGEST  # it may go on in the next piece
        if command == ord("["):
            if found := _TERMINAL.match(data, at):
                return found.end()
            return at + (_LONGEST if more and _TERMINAL.match(data[at:] + b"m") else 2)
        if found := _PCL.match(data, at):
            carried = _PCL_DATA.search(found.group()) if command in b"*&()" else None
            return found.end() + (min(int(carried[1]), GRAPHIC_LIMIT) if carried else 0)
        if command != ord("%") and more and (data[at + 2 : at + 3].isalnum() or at + 2 == len(data)):
            return at + _LONGEST
        if command == ord("("):  # ESC ( c nL nH, and so many bytes
            return _sized(data, at, final, header=5, each=1)
        if command == ord("*"):  # ESC * m nL nH: a picture, one byte a column or three
            wide = data[at + 2] >= 32 if at + 2 < len(data) else False
            return _sized(data, at, final, header=5, each=3 if wide else 1)
    if command in _PICTURES:
        return _sized(data, at, final, header=4, each=1)
    if command == ord("^"):
        return _sized(data, at, final, header=5, each=2)
    if command in _LISTS:
        end = data.find(b"\x00", at + 2, at + 2 + 33)
        return end + 1 if end >= 0 else at + 2 if final or len(data) - at > 35 else at + 36
    if command == ord("C"):  # a page's length, in lines or, after a NUL, in inches
        return at + (4 if data[at + 2 : at + 3] == b"\x00" else 3)
    if command in _THREE:
        return at + 5
    if command in _TWO:
        return at + 4
    if command in _ONE:
        return at + 3
    return at + 2  # one of _PLAIN, or one nobody has written down


def _sized(data: bytes, at: int, final: bool, *, header: int, each: int) -> int:
    """The end of a code that says how many bytes come with it, as its last two bytes say. When those bytes are lines of
    text, it was some other printer's code, and only its letter goes."""
    if at + header > len(data):
        return at + header
    size = (data[at + header - 2] + 256 * data[at + header - 1]) * each
    body = data[at + header : at + header + min(size, _JUDGED)]
    if len(body) < min(size, _JUDGED) and not final:
        return at + header + size  # the rest of it comes with the next piece
    if body.count(b"\r\n") > 2 or (len(body) > 64 and sum(0x20 <= b < 0x7F for b in body) > 0.9 * len(body)):
        return at + 2
    return at + header + size


class Codes:
    """Takes a printer's codes out of a file that comes in pieces."""

    def __init__(self) -> None:
        self._kept = b""
        self.found = 0  # codes only a printer has a use for
        self.stray = 0  # control bytes that are part of no code

    def feed(self, data: bytes, *, final: bool = False) -> bytes:
        data = self._kept + data
        self._kept = b""
        out, at = bytearray(), 0
        while (code := data.find(ESC, at)) >= 0:
            out += data[at:code]
            end = _code_end(data, code, final)
            if end > len(data) and not final:
                self._kept = data[code:]
                at = len(data)
                break
            self.found += bool(_PRINTING.match(data, code))
            at = min(end, len(data))
        out += data[at:]
        self.found += sum(out.count(b) for b in (0x0E, 0x0F, 0x12))
        plain = bytes(out).translate(None, _DROPPED)
        self.stray += len(out) - len(plain) - sum(out.count(b) for b in (0x0E, 0x0F, 0x11, 0x12, 0x13, 0x14))
        return plain


def without_codes(data: bytes) -> tuple[bytes, Codes]:
    """The start of a file without its printer's codes, and what they were."""
    codes = Codes()
    return codes.feed(data, final=True), codes


def typed(line: str) -> str:
    """A line as it looks on paper: what was typed over itself (bold, or underlined) once, tabs as spaces."""
    line = line.expandtabs(8)
    if "\b" not in line and "\r" not in line:
        return line.rstrip()
    paper: list[str] = []
    at = 0
    for char in line:
        if char == "\r":
            at = 0
        elif char == "\b":
            at = max(0, at - 1)
        else:
            if at == len(paper):
                paper.append(char)
            elif char not in " _" or paper[at] == " ":
                paper[at] = char
            at += 1
    return "".join(paper).rstrip()


# --------------------------------------------------------------------------------------------- lines and what they are
BARS = "|│║┃"
_DRAWN = "─═━┼╬├┤┬┴╔╗╚╝┌┐└┘╠╣╦╩╪╫╞╡╟╢╤╧╥╨╓╖╙╜╒╕╘╛"
_RULE = re.compile(rf"[-=_*~+{re.escape(BARS)}{_DRAWN}\s]+")
_RUN = re.compile(rf"([-=_*~{_DRAWN}])\1{{2,}}")
SPAN = re.compile(rf"[^\s{re.escape(BARS)}]+(?: [^\s{re.escape(BARS)}]+)*")

Span = tuple[int, int, str]


def is_rule(line: str) -> bool:
    """A line that only divides: dashes, the edge of a box."""
    return bool(_RULE.fullmatch(line)) and bool(_RUN.search(line))


def spans(line: str) -> list[Span]:
    """What stands on a line, as the eye parts it: two spaces, or a bar, between one and the next."""
    return [(m.start(), m.end(), m.group()) for m in SPAN.finditer(line)]


# ----------------------------------------------------------------------------------------- telling it from others
PRINTED_NAMES = frozenset({".prn", ".lst", ".lis", ".rpt", ".spl"})
_LOOKED_AT = 400  # lines
_SEPARATORS = {",": re.compile(r"(?<!\d),|,(?!\d)"), ";": re.compile(";"), "\t": re.compile("\t")}
# A value in quotes. A line break or a separator in it is the value's own.
_QUOTED = re.compile(r"""(?<![^,;\t\r\n])(["'])(?:(?!\1).|\1\1)*?\1(?=[,;\t\r\n]|\Z)""", re.S)


def _separated(lines: list[str]) -> bool:
    """Whether most lines have the same number of commas, semicolons or tabs: columns already."""
    for separator in _SEPARATORS.values():
        counts = Counter(n for line in lines if (n := len(separator.findall(line))))
        if counts and counts.most_common(1)[0][1] >= 0.6 * len(lines):
            return True
    return False


def _barred(lines: list[str]) -> bool:
    counts = Counter(n for line in lines if (n := line.count("|")))
    return bool(counts) and counts.most_common(1)[0][1] >= 0.6 * len(lines)


def _aligned(tables: list[str]) -> bool:
    """Whether the lines leave the same places empty, under a first line without a figure: columns, nothing drawn."""
    first, rest = tables[0], tables[1:]
    if len(rest) < 8 or any(c.isdigit() for c in first):
        return False
    if sum(any(c.isdigit() for c in line) for line in rest) < 0.5 * len(rest):
        return False
    width = max(len(line) for line in tables)
    empty = [all(len(line) <= p or line[p] == " " for line in tables) for p in range(width)]
    gaps = re.findall("1{2,}", "".join("1" if e else "0" for e in empty).strip("1"))
    return len(gaps) >= 2


def looks_printed(text: str, extension: str | None, codes: int) -> bool:
    """Whether the start of a file that is text and nothing better is a printed report: columns laid out with spaces,
    and something that only a page on paper has a use for."""
    text = text.removeprefix("\ufeff")
    pages = "\f" in text
    lines = [typed(line) for line in _pages(text)[:_LOOKED_AT]]
    written = [line for line in lines if line]
    rules = [line for line in written if is_rule(line)]
    said = [line for line in written if not is_rule(line)]
    records = [line for line in _pages(_QUOTED.sub("x", text))[:_LOOKED_AT] if line.strip()]
    if not said or _separated(records):
        return False
    drawn = len(rules) >= 2 or any(len(spans_of_rule(line)) >= 3 for line in rules)
    if _barred(said) and not drawn:
        return False
    wide, two = [line for line in said if len(spans(line)) >= 3], [s for s in said if len(spans(s)) >= 2]
    if not (len(wide) >= 3 and len(wide) >= 0.25 * len(said)) and not (
        len(two) >= 3 and len(two) >= 0.5 * len(said) and (drawn or codes)
    ):
        return drawn and _in_columns(said)
    return bool(codes or pages or drawn or extension in PRINTED_NAMES) or _aligned(two)


def _in_columns(lines: list[str]) -> bool:
    """Whether columns stand one space apart: the lines with a figure leave places empty that part their words."""
    rows = [line for line in lines if any(c.isdigit() for c in line)]
    if len(rows) < 5:
        return False
    width = max(len(row) for row in rows)
    held = [sum(at < len(row) and row[at] != " " for row in rows) for at in range(width)]
    empty = [at for at in range(1, width - 1) if held[at] <= 0.2 * len(rows)]
    parts = [at for at in empty if min(held[at - 1], held[at + 1]) >= 0.4 * len(rows)]
    return len(parts) >= 2


def _pages(text: str) -> list[str]:
    """A file's lines, one that a page break cuts being two."""
    return re.split(r"\r\n|\n|\f|\x0b" if "\n" in text else r"\r|\f", text)


def spans_of_rule(line: str) -> list[tuple[int, int]]:
    """The pieces of a divided rule (``----- ---- ------``, ``+-----+----+``): each is as wide as its column."""
    return [(m.start(), m.end()) for m in re.finditer(r"([-=_*~─═━])\1*", line)]


def digits_aside(line: str) -> str:
    """A line as it is on every page: its figures (a page's number, the time) and its spacing do not count."""
    return " ".join(re.sub(r"\d+", "0", line).split())


def widest(lines: Iterable[str]) -> int:
    return max((len(line) for line in lines), default=0)

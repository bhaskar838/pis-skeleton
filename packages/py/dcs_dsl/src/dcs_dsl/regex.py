"""Regular expressions in DSL functions: a subset that RE2 (DuckDB) and Postgres read the same way.

A pattern is parsed here and written out again in a canonical form, which goes into the SQL as a bound parameter.
What the subset allows: literal characters, ``.`` (any character but a line break), classes (``[a-z0-9_]``,
``[^,]``), ``\\d \\w \\s`` and their negations (ASCII digits and word characters; space, tab, line breaks and the
no-break space), escaped punctuation (``\\.``, ``\\(``), groups (``(...)`` captures, ``(?:...)`` does not),
alternation, the greedy quantifiers ``* + ? {n} {n,} {n,m}``, ``^`` at the start, ``$`` at the end and ``(?i)``
before everything for case-insensitive matching.

What it leaves out, and why: back-references and look-around (neither engine has both), lazy quantifiers (the two
engines decide greediness differently), a repetition inside a repeated group (backtracking in Postgres can then take
exponential time), word boundaries and named classes (different definitions), and a pattern that matches empty text
(the engines step over empty matches differently).

One difference remains. When the same text can be matched in two ways at the same place (``(a|ab)``), RE2 takes the
first alternative and Postgres the longest. Loads and dry runs run in DuckDB, so they never disagree with each other;
only the Postgres copy of a helper could (ADR-0064).
"""

from __future__ import annotations

from dataclasses import dataclass

MAX_PATTERN = 200  # characters
MAX_GROUPS = 9  # capture groups: a replacement refers to \1 .. \9
MAX_REPEAT = 100  # the largest count in {n,m}
MAX_NESTING = 10  # groups inside groups

NBSP = " "
_META = set(".^$*+?()[]{}|\\")
_CLASS_SPECIAL = set("]\\^-[")
_ESCAPABLE = set(".^$*+?()[]{}|/-,:#&~=!<>@%'\"`;_ ")  # punctuation a pattern may escape
_DIGIT = (("0", "9"),)
_WORD = (("0", "9"), ("A", "Z"), ("_", "_"), ("a", "z"))
_SPACE = ((" ", " "), ("\t", "\t"), ("\n", "\n"), ("\r", "\r"), (NBSP, NBSP))
_SHORTHANDS: dict[str, tuple[tuple[str, str], ...]] = {"d": _DIGIT, "w": _WORD, "s": _SPACE}
_CONTROL = {"\t": "\\t", "\n": "\\n", "\r": "\\r"}
_WRITTEN = {"t": "\t", "n": "\n", "r": "\r"}


class PatternError(ValueError):
    """A pattern outside the subset; ``offset`` is where, counted from 0."""

    def __init__(self, message: str, offset: int) -> None:
        super().__init__(f"{message} (at character {offset + 1} of the pattern)")
        self.message = message
        self.offset = offset


@dataclass(frozen=True)
class Pattern:
    source: str
    flags: str  # "(?i)" or ""
    body: str  # canonical, without the flags
    groups: int

    @property
    def sql(self) -> str:
        return self.flags + self.body

    @property
    def wrapped(self) -> str:
        """The whole match as group 1, the pattern's own groups after it (Postgres has no group 0)."""
        return f"{self.flags}({self.body})"


def _char(c: str) -> str:
    """One literal character outside a class."""
    if c in _CONTROL:
        return _CONTROL[c]
    return "\\" + c if c in _META else c


def _class_char(c: str) -> str:
    if c in _CONTROL:
        return _CONTROL[c]
    return "\\" + c if c in _CLASS_SPECIAL else c


def _class(ranges: list[tuple[str, str]], negated: bool) -> str:
    items = sorted(set(ranges))
    body = "".join(_class_char(a) if a == b else f"{_class_char(a)}-{_class_char(b)}" for a, b in items)
    return f"[{'^' if negated else ''}{body}]"


class _Parser:
    def __init__(self, source: str) -> None:
        self.s = source
        self.i = 0
        self.groups = 0

    def error(self, message: str, at: int | None = None) -> PatternError:
        return PatternError(message, self.i if at is None else at)

    def peek(self, k: int = 0) -> str:
        j = self.i + k
        return self.s[j] if j < len(self.s) else ""

    # ------------------------------------------------------------------------- whole pattern
    def pattern(self) -> Pattern:
        flags = ""
        if self.s.startswith("(?i)"):
            flags, self.i = "(?i)", 4
        start = ""
        if self.peek() == "^":
            start, self.i = "^", self.i + 1
        body, nullable, _ = self.alternation(0)
        if self.i < len(self.s):  # pragma: no cover - alternation stops only at the end or a ")" it reports
            raise self.error("unexpected character")
        if nullable:
            raise PatternError("the pattern matches empty text: say what it must find", 0)
        return Pattern(self.s, flags, start + body, self.groups)

    def alternation(self, depth: int) -> tuple[str, bool, bool]:
        """Text, whether it can match empty text, whether it repeats anything."""
        branches = [self.sequence(depth)]
        while self.peek() == "|":
            self.i += 1
            branches.append(self.sequence(depth))
        return (
            "|".join(b for b, _, _ in branches),
            any(n for _, n, _ in branches),
            any(r for _, _, r in branches),
        )

    def sequence(self, depth: int) -> tuple[str, bool, bool]:
        parts: list[str] = []
        nullable, repeats = True, False
        while self.i < len(self.s) and self.peek() not in "|)":
            if self.peek() == "$":
                if self.i != len(self.s) - 1 or depth:
                    raise self.error("$ only at the end of the pattern")
                self.i += 1
                parts.append("$")
                continue
            text, atom_nullable, atom_repeats = self.atom(depth)
            text, atom_nullable, atom_repeats = self.quantified(text, atom_nullable, atom_repeats)
            parts.append(text)
            nullable = nullable and atom_nullable
            repeats = repeats or atom_repeats
        if self.peek() == ")" and not depth:
            raise self.error("a ) without its (")
        return "".join(parts), nullable, repeats

    # ------------------------------------------------------------------------- atoms
    def atom(self, depth: int) -> tuple[str, bool, bool]:
        c = self.peek()
        if c == "(":
            return self.group(depth)
        if c == "[":
            return self.character_class(), False, False
        if c == ".":
            self.i += 1
            return "[^\\n]", False, False
        if c == "\\":
            return self.escape(), False, False
        if c == "^":
            raise self.error("^ only at the start of the pattern")
        if c in "*+?{":
            raise self.error(f"{c} has nothing to repeat")
        self.i += 1
        return _char(c), False, False

    def group(self, depth: int) -> tuple[str, bool, bool]:
        at = self.i
        if depth + 1 > MAX_NESTING:
            raise self.error(f"groups are nested more than {MAX_NESTING} deep")
        self.i += 1
        capture = True
        if self.peek() == "?":
            if self.peek(1) != ":":
                raise self.error("only (?:...) groups and (?i) at the start: no look-around or named groups")
            capture, self.i = False, self.i + 2
        if capture:
            self.groups += 1
            if self.groups > MAX_GROUPS:
                raise self.error(f"at most {MAX_GROUPS} capture groups")
        text, nullable, repeats = self.alternation(depth + 1)
        if self.peek() != ")":
            raise self.error("a ( is not closed", at)
        self.i += 1
        return f"({'' if capture else '?:'}{text})", nullable, repeats

    def escape(self) -> str:
        at = self.i
        c = self.peek(1)
        self.i += 2
        if c in _SHORTHANDS:
            return _class(list(_SHORTHANDS[c]), False)
        if c.lower() in _SHORTHANDS:
            return _class(list(_SHORTHANDS[c.lower()]), True)
        if c in _WRITTEN:
            return _char(_WRITTEN[c])
        if c == "\\":
            raise self.error("a pattern cannot match a backslash", at)
        if c in _ESCAPABLE:
            return _char(c)
        if not c:
            raise self.error("the pattern ends with a \\", at)
        raise self.error(
            f"unsupported escape \\{c}: use \\d, \\w, \\s, \\D, \\W, \\S or \\ before punctuation", at
        )

    def character_class(self) -> str:
        at = self.i
        self.i += 1
        negated = self.peek() == "^"
        if negated:
            self.i += 1
        ranges: list[tuple[str, str]] = []
        first = True
        while True:
            c = self.peek()
            if not c:
                raise self.error("a [ is not closed", at)
            if c == "]" and not first:
                self.i += 1
                break
            first = False
            if c == "[" and self.peek(1) in ":.=":
                raise self.error("named classes such as [:alpha:] are not supported: write the characters")
            low = self.class_item(ranges)
            if low is None:
                continue
            if self.peek() == "-" and self.peek(1) not in ("]", ""):
                dash = self.i
                self.i += 1
                high = self.class_item(ranges)
                if high is None:
                    raise self.error("a range ends with a class such as \\d", dash)
                if not (low.isascii() and high.isascii()):
                    raise self.error("a range runs between ASCII characters", dash)
                if low > high:
                    raise self.error(f"the range {low}-{high} runs backwards", dash)
                ranges.append((low, high))
            else:
                ranges.append((low, low))
        return _class(ranges, negated)

    def class_item(self, ranges: list[tuple[str, str]]) -> str | None:
        """One character of a class, or None after adding a shorthand's ranges."""
        c = self.peek()
        if c != "\\":
            self.i += 1
            return c
        at = self.i
        e = self.peek(1)
        self.i += 2
        if e in _SHORTHANDS:
            ranges.extend(_SHORTHANDS[e])
            return None
        if e in _WRITTEN:
            return _WRITTEN[e]
        if e == "\\":
            raise self.error("a pattern cannot match a backslash", at)
        if e in _ESCAPABLE:
            return e
        if not e:
            raise self.error("the pattern ends with a \\", at)
        raise self.error(f"\\{e} is not allowed in a class: use \\d, \\w, \\s or \\ before punctuation", at)

    # ------------------------------------------------------------------------- quantifiers
    def quantified(self, text: str, nullable: bool, repeats: bool) -> tuple[str, bool, bool]:
        c = self.peek()
        if c not in ("*", "+", "?", "{"):
            return text, nullable, repeats
        at = self.i
        if c == "{":
            low, high = self.bounds()
            q = f"{{{low}}}" if low == high else f"{{{low},{'' if high is None else high}}}"
            empty = low == 0
        else:
            self.i += 1
            q, empty = c, c != "+"
        if self.peek() in ("?", "+", "*", "{"):
            raise self.error("one quantifier per item: no lazy (*?) or possessive (*+) forms")
        if repeats:
            raise self.error("a repeated group cannot itself contain a repetition", at)
        return text + q, nullable or empty, True

    def bounds(self) -> tuple[int, int | None]:
        at = self.i
        end = self.s.find("}", self.i)
        inside = self.s[self.i + 1 : end] if end > 0 else ""
        low_text, comma, high_text = inside.partition(",")
        if end < 0 or not low_text.isdigit() or (high_text and not high_text.isdigit()):
            raise self.error("a count is written {n}, {n,} or {n,m}", at)
        low = int(low_text)
        high = None if comma and not high_text else int(high_text or low_text)
        if max(low, high or 0) > MAX_REPEAT:
            raise self.error(f"counts go up to {MAX_REPEAT}", at)
        if high is not None and high < low:
            raise self.error("in {n,m}, m is at least n", at)
        if high == 0:
            raise self.error("{0} repeats nothing", at)
        self.i = end + 1
        return low, high


def pattern(source: str) -> Pattern:
    """Check a pattern against the subset and give its canonical form; ``PatternError`` says what and where."""
    if len(source) > MAX_PATTERN:
        raise PatternError(f"a pattern has at most {MAX_PATTERN} characters", MAX_PATTERN)
    if not source:
        raise PatternError("the pattern is empty", 0)
    return _Parser(source).pattern()


def replacement(text: str, groups: int, *, postgres: bool) -> str:
    """A replacement with ``\\1`` .. ``\\9`` for groups and ``\\0`` for the whole match, as the engine writes it."""
    out: list[str] = []
    i = 0
    while i < len(text):
        c = text[i]
        if c != "\\":
            out.append(c)
            i += 1
            continue
        n = text[i + 1] if i + 1 < len(text) else ""
        if not n.isdigit() or not n.isascii():
            raise PatternError(
                "in a replacement, \\ is followed by a group number (\\0 is the whole match)", i
            )
        if int(n) > groups:
            raise PatternError(f"the pattern has no group {n}", i)
        out.append("\\&" if postgres and n == "0" else f"\\{n}")
        i += 2
    return "".join(out)

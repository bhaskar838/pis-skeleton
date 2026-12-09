"""Grammar and syntax tree of the Transform DSL (SPEC §6.4).

An expression is a function call, a bare name (only meaningful as a type in ``cast``), a map of text keys to values
(only meaningful in ``map_values``) or a literal: text in double quotes with JSON escapes, a number, ``true``,
``false`` or ``null``. Lark's LALR(1) parser builds the tree without recursion and nothing in it is evaluated. Every
node keeps its line and column for error messages.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from decimal import Decimal
from functools import cache

from lark import Lark, Token, Transformer, v_args
from lark.exceptions import UnexpectedCharacters, UnexpectedInput, UnexpectedToken

MAX_SOURCE = 2000  # characters
MAX_DEPTH = 24  # nested calls
MAX_ARGS = 32  # arguments of one call
MAX_PAIRS = 100  # entries of one map
MAX_INT = 2**63 - 1  # bigint
MAX_INTEGER_DIGITS = 28  # decimal(38,10)
MAX_FRACTION_DIGITS = 10

GRAMMAR = r"""
?start: expr
?expr: call
     | map
     | STRING -> string
     | NUMBER -> number
     | NAME -> name
call: NAME "(" [args] ")"
args: expr ("," expr)*
map: LBRACE [pairs] "}"
pairs: pair ("," pair)*
pair: STRING ":" expr

LBRACE: "{"
NAME: /[A-Za-z_][A-Za-z0-9_]*/
STRING: /"([^"\\\x00-\x1f]|\\(["\\\/bfnrt]|u[0-9a-fA-F]{4}))*"/
NUMBER: /-?(0|[1-9][0-9]*)(\.[0-9]+)?/
%ignore /[ \t\r\n]+/
"""

_KEYWORDS: dict[str, bool | None] = {"true": True, "false": False, "null": None}
_TERMINALS = {
    "LPAR": "'('",
    "RPAR": "')'",
    "COMMA": "','",
    "RBRACE": "'}'",
    "COLON": "':'",
    "$END": "the end",
}
_VALUES = {"NAME", "STRING", "NUMBER", "LBRACE"}  # what can start an expression

LiteralValue = str | int | Decimal | bool | None


class DslError(ValueError):
    """A problem with an expression, at a line and column (both from 1; 0 when the position is unknown)."""

    def __init__(self, message: str, line: int = 0, column: int = 0) -> None:
        super().__init__(f"{message} (line {line}, column {column})" if line else message)
        self.message = message
        self.line = line
        self.column = column


@dataclass(frozen=True)
class Call:
    name: str
    args: tuple[Expr, ...]
    line: int = 0
    column: int = 0


@dataclass(frozen=True)
class Literal:
    value: LiteralValue
    line: int = 0
    column: int = 0


@dataclass(frozen=True)
class Name:
    name: str
    line: int = 0
    column: int = 0


@dataclass(frozen=True)
class Map:
    """``{"key": value, ...}``: text keys, in the order written."""

    pairs: tuple[tuple[str, Expr], ...]
    line: int = 0
    column: int = 0


Expr = Call | Literal | Name | Map


def _string(token: Token) -> str:
    value = json.loads(token.value)
    if not isinstance(value, str):  # pragma: no cover - the grammar only lets strings through
        raise TypeError("not a string")
    if any(ch == "\x00" or "\ud800" <= ch <= "\udfff" for ch in value):
        raise DslError("text cannot contain \\u0000 or a lone surrogate", token.line or 0, token.column or 0)
    return value


def _number(token: Token) -> int | Decimal:
    text: str = token.value
    line, column = token.line or 0, token.column or 0
    if "." not in text:
        value = int(text)
        if abs(value) > MAX_INT:
            raise DslError("the number is too large for a whole number (64 bits)", line, column)
        return value
    whole, fraction = text.lstrip("-").split(".")
    if len(whole) > MAX_INTEGER_DIGITS or len(fraction) > MAX_FRACTION_DIGITS:
        raise DslError(
            f"a decimal has at most {MAX_INTEGER_DIGITS} digits before the point and {MAX_FRACTION_DIGITS} after",
            line,
            column,
        )
    return Decimal(text)


@v_args(inline=True)
class _Builder(Transformer[Token, Expr]):
    def string(self, token: Token) -> Literal:
        return Literal(_string(token), token.line or 0, token.column or 0)

    def number(self, token: Token) -> Literal:
        return Literal(_number(token), token.line or 0, token.column or 0)

    def name(self, token: Token) -> Literal | Name:
        if token.value in _KEYWORDS:
            return Literal(_KEYWORDS[token.value], token.line or 0, token.column or 0)
        return Name(token.value, token.line or 0, token.column or 0)

    def args(self, *exprs: Expr) -> tuple[Expr, ...]:
        return exprs

    def call(self, name: Token, args: tuple[Expr, ...] | None) -> Call:
        args = args or ()
        if len(args) > MAX_ARGS:
            raise DslError(f"a call takes at most {MAX_ARGS} arguments", name.line or 0, name.column or 0)
        return Call(name.value, args, name.line or 0, name.column or 0)

    def pair(self, key: Token, value: Expr) -> tuple[str, Expr]:
        return _string(key), value

    def pairs(self, *items: tuple[str, Expr]) -> tuple[tuple[str, Expr], ...]:
        return items

    def map(self, brace: Token, pairs: tuple[tuple[str, Expr], ...] | None) -> Map:
        pairs = pairs or ()
        line, column = brace.line or 0, brace.column or 0
        if len(pairs) > MAX_PAIRS:
            raise DslError(f"a map has at most {MAX_PAIRS} entries", line, column)
        return Map(pairs, line, column)


@cache
def _parser() -> Lark:
    return Lark(GRAMMAR, parser="lalr", transformer=_Builder(), maybe_placeholders=True)


def _check_depth(source: str) -> None:
    """Reject deep nesting (calls and maps) before parsing, so nothing later recurses deeper than ``MAX_DEPTH``."""
    depth, line, column = 0, 1, 0
    in_string = escaped = False
    for ch in source:
        column += 1
        if ch == "\n":
            line, column = line + 1, 0
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
        elif ch == '"':
            in_string = True
        elif ch in "({":
            depth += 1
            if depth > MAX_DEPTH:
                raise DslError(f"calls are nested more than {MAX_DEPTH} deep", line, column)
        elif ch in ")}":
            depth -= 1


def _end(source: str) -> tuple[int, int]:
    lines = source.split("\n")
    return len(lines), len(lines[-1]) + 1


def _innermost(source: str, end: int) -> str:
    """The innermost bracket still open before ``end``: ``(``, ``{`` or ``""`` at the top level."""
    stack: list[str] = []
    in_string = escaped = False
    for ch in source[:end]:
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
        elif ch == '"':
            in_string = True
        elif ch in "({":
            stack.append(ch)
        elif ch in ")}" and stack:
            stack.pop()
    return stack[-1] if stack else ""


# LALR shares parser states between calls and maps, so the tokens it expects can include closers that do not fit
# where the error is: these are dropped by the innermost open bracket (at the top level, only the end fits).
_MISFITS = {"(": {"RBRACE", "COLON"}, "{": {"RPAR"}, "": {"RPAR", "RBRACE", "COMMA", "COLON"}}


def _expected(source: str, error: UnexpectedToken) -> str:
    start = error.token.start_pos if error.token.type != "$END" else None
    misfits = _MISFITS[_innermost(source, len(source) if start is None else start)]
    names = {t for t in error.expected if t not in misfits}
    if names != set(error.expected) and not names:
        names = {"$END"}
    # Text alone, without names or numbers, is expected only where a map key goes.
    key = "STRING" in names and "NAME" not in names
    expected = sorted({
        "a key in double quotes" if key and t == "STRING"
        else "an expression" if t in _VALUES
        else _TERMINALS.get(t, t)
        for t in names
    })  # fmt: skip
    return f", expected {' or '.join(expected)}" if expected else ""


def _syntax_error(source: str, error: UnexpectedInput) -> DslError:
    if isinstance(error, UnexpectedCharacters):
        hint = ": text is written in double quotes" if error.char == "'" else ""
        return DslError(f"unexpected character {error.char!r}{hint}", error.line, error.column)
    if isinstance(error, UnexpectedToken):
        wanted = _expected(source, error)
        if error.token.type == "$END":
            return DslError(f"the expression ends too early{wanted}", *_end(source))
        return DslError(f"unexpected {error.token.value!r}{wanted}", error.line, error.column)
    return DslError(str(error).splitlines()[0])  # pragma: no cover - LALR raises only the two above


def parse(source: str) -> Expr:
    """Parse one expression; ``DslError`` says what is wrong and where."""
    if len(source) > MAX_SOURCE:
        raise DslError(f"the expression is longer than {MAX_SOURCE} characters")
    if not source.strip():
        raise DslError("the expression is empty")
    _check_depth(source)
    try:
        tree = _parser().parse(source)
    except UnexpectedInput as error:
        raise _syntax_error(source, error) from None
    if not isinstance(
        tree, Call | Literal | Name | Map
    ):  # pragma: no cover - the transformer builds every node
        raise TypeError("the parser returned an unexpected tree")
    return tree


def unparse(expr: Expr) -> str:
    """The expression in its canonical form: one space after commas and colons, JSON text, no other spaces."""
    if isinstance(expr, Call):
        return f"{expr.name}({', '.join(unparse(a) for a in expr.args)})"
    if isinstance(expr, Name):
        return expr.name
    if isinstance(expr, Map):
        pairs = ", ".join(f"{json.dumps(k, ensure_ascii=False)}: {unparse(v)}" for k, v in expr.pairs)
        return "{" + pairs + "}"
    value = expr.value
    if value is None or isinstance(value, bool):
        return {None: "null", True: "true", False: "false"}[value]
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    return str(value)

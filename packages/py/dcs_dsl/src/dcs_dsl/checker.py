"""Type checker: turns a syntax tree into a typed tree, or says exactly what is wrong and where.

Columns come from the dataset's own column list; formats, locales and regions are checked against the fixed tables
in ``formats``, so everything the compiler later writes into SQL is either a quoted column name, a bound parameter
or text it builds itself from those tables.
"""

from __future__ import annotations

import difflib
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, replace

from dcs_dsl.formats import (
    AMOUNT_LOCALES,
    DATE_UNITS,
    PHONE_REGIONS,
    DateFormat,
    DateTimeFormat,
    PhoneRegion,
    date_format,
    datetime_format,
    time_zone,
)
from dcs_dsl.regex import Pattern, PatternError, pattern, replacement
from dcs_dsl.syntax import Call, DslError, Expr, Literal, LiteralValue, Map, Name, parse
from dcs_dsl.types import DslType, assignable, unify

T = DslType

# DuckDB expands the helper macros in place, so an argument used n times in a macro body is copied n times. The
# weight of an expression bounds its size after expansion; MAX_WEIGHT keeps a hostile expression from blowing up.
MAX_WEIGHT = 10_000
LOOKUP_WEIGHT = 20  # a lookup's join, planned once: the expression reads its result as a column (see sql.py)

MAX_SPLIT_PART = 100  # split_part's part number, counted from either end


@dataclass(frozen=True)
class Extract:
    """regex_extract: the pattern and the group (0: the whole match)."""

    pattern: Pattern
    group: int


@dataclass(frozen=True)
class Replace:
    """regex_replace: the pattern and the replacement as each engine writes it."""

    pattern: Pattern
    duckdb: str
    postgres: str


@dataclass(frozen=True)
class Split:
    separator: str
    part: int


@dataclass(frozen=True)
class Choices:
    """map_values: the keys in the order written and their values (all of the result's type)."""

    pairs: tuple[tuple[str, LiteralValue], ...]


@dataclass(frozen=True)
class Lookup:
    """lookup: the dataset's alias and the columns it reads."""

    alias: str
    key_column: str
    value_column: str


Option = (
    LiteralValue
    | DateFormat
    | DateTimeFormat
    | PhoneRegion
    | Pattern
    | Extract
    | Replace
    | Split
    | Choices
    | Lookup
)


@dataclass(frozen=True)
class Typed:
    """A checked expression. ``option`` holds what is fixed at compile time: the column name of ``col``, the value
    of ``lit``, the target type of ``cast``, the format of ``parse_date`` and ``parse_datetime``, whether
    ``parse_amount``'s locale writes a decimal comma, the region of ``phone_e164``, the pattern of the ``regex_``
    functions, the separator and part of ``split_part``, the pairs of ``map_values``, the unit of ``date_trunc``,
    the zone of ``local_date`` and the dataset and columns of ``lookup``."""

    fn: str
    type: DslType
    args: tuple[Typed, ...] = ()
    option: Option = None
    line: int = 0
    column: int = 0
    weight: int = 1


_BLANKS = " \t\n\r\u00a0"  # as dsl_trim
TEXT = frozenset({T.TEXT})
NUMBER = frozenset({T.INT, T.DECIMAL})
KEY = frozenset({T.TEXT, T.INT, T.DATE, T.BOOL})
BOOL = frozenset({T.BOOL})
DATE = frozenset({T.DATE})
TIMESTAMP = frozenset({T.TIMESTAMP})
SERIAL = frozenset({T.TEXT, T.INT, T.DECIMAL})

CAST_TARGETS = (T.TEXT, T.INT, T.DECIMAL, T.BOOL, T.DATE)
CASTS: dict[DslType, frozenset[DslType]] = {
    T.TEXT: frozenset(CAST_TARGETS),
    T.INT: frozenset({T.INT, T.TEXT, T.DECIMAL}),
    T.DECIMAL: frozenset({T.DECIMAL}),
    T.BOOL: frozenset({T.BOOL, T.TEXT}),
    T.DATE: frozenset({T.DATE, T.TEXT}),
}
# Copies of the argument a cast makes (see sql.py): parse_date for text -> date, three extracts for date -> text.
CAST_WEIGHTS = {(T.TEXT, T.INT): 2, (T.TEXT, T.DECIMAL): 2, (T.TEXT, T.DATE): 26, (T.DATE, T.TEXT): 3}


def _describe(types: frozenset[DslType]) -> str:
    if types == NUMBER:
        return "a number (int or decimal)"
    return " or ".join(sorted(types))


def _position(node: Expr) -> tuple[int, int]:
    return node.line, node.column


def _hint(name: str, choices: list[str]) -> str:
    close = difflib.get_close_matches(name, choices, n=1)
    return f": did you mean {close[0]!r}?" if close else ""


class _Checker:
    def __init__(self, columns: Mapping[str, DslType], lookups: Mapping[str, Collection[str]]) -> None:
        self.columns = columns
        self.lookups = lookups
        self.hoisted = 0  # the weight of the lookups, computed once each before the expression
        self.functions: dict[str, Callable[[Call], Typed]] = {
            "col": self.col,
            "lit": self.lit,
            "cast": self.cast,
            "trim": self.text_fn,
            "lower": self.text_fn,
            "upper": self.text_fn,
            "title": self.text_fn,
            "coalesce": self.coalesce,
            "concat": self.concat,
            "parse_date": self.parse_date,
            "parse_amount": self.parse_amount,
            "to_minor": self.to_minor,
            "phone_e164": self.phone_e164,
            "email_norm": self.email_norm,
            "hash_id": self.hash_id,
            "parse_datetime": self.parse_datetime,
            "excel_serial_to_date": self.excel_serial_to_date,
            "from_unix": self.from_unix,
            "local_date": self.local_date,
            "date_trunc": self.date_trunc,
            "regex_match": self.regex_match,
            "regex_extract": self.regex_extract,
            "regex_replace": self.regex_replace,
            "split_part": self.split_part,
            "nullif": self.nullif,
            "map_values": self.map_values,
            "gstin_norm": self.gstin_norm,
            "if_": self.if_,
            "is_null": self.is_null,
            "sum_cols": self.sum_cols,
            "lookup": self.lookup,
        }

    # ---------------------------------------------------------------------------------------- helpers

    def value(self, node: Expr) -> Typed:
        if isinstance(node, Literal):
            return self.literal(node)
        if isinstance(node, Map):
            raise DslError("a map is written only as the second argument of map_values", *_position(node))
        if isinstance(node, Name):
            hint = f'write col("{node.name}") for a column or "{node.name}" for text'
            raise DslError(f"unknown name {node.name!r}: {hint}", *_position(node))
        check = self.functions.get(node.name)
        if check is None:
            if node.name.lower() in self.functions:
                raise DslError(f"function names are lower case: {node.name.lower()}", *_position(node))
            raise DslError(
                f"unknown function {node.name!r}{_hint(node.name, list(self.functions))}", *_position(node)
            )
        return check(node)

    @staticmethod
    def literal(node: Literal) -> Typed:
        value = node.value
        if isinstance(value, str):
            # Empty text is null, as empty cells are; spaces are kept (they separate words in concat).
            return Typed("lit", T.TEXT, option=value or None, line=node.line, column=node.column)
        kind = (
            T.NULL if value is None
            else T.BOOL if isinstance(value, bool)
            else T.INT if isinstance(value, int)
            else T.DECIMAL
        )  # fmt: skip
        return Typed("lit", kind, option=value, line=node.line, column=node.column)

    @staticmethod
    def arity(call: Call, low: int, high: int | None = None) -> None:
        n = len(call.args)
        if low <= n and (high is None or n <= high):
            return
        what = f"at least {low}" if high is None else str(low) if low == high else f"{low} or {high}"
        raise DslError(f"{call.name} takes {what} argument{'s' if what != '1' else ''}, got {n}",
                       *_position(call))  # fmt: skip

    def arg(self, call: Call, i: int, allowed: frozenset[DslType]) -> Typed:
        typed = self.value(call.args[i])
        if typed.type is not T.NULL and typed.type not in allowed:
            raise DslError(
                f"{call.name} needs {_describe(allowed)} here, not {typed.type}", *_position(call.args[i])
            )
        return typed

    @staticmethod
    def option(call: Call, i: int, what: str) -> str:
        node = call.args[i]
        if not isinstance(node, Literal) or not isinstance(node.value, str):
            raise DslError(f"the {what} of {call.name} is written as text in double quotes", *_position(node))
        return node.value

    @staticmethod
    def whole(call: Call, i: int, what: str) -> int:
        node = call.args[i]
        if not isinstance(node, Literal) or isinstance(node.value, bool) or not isinstance(node.value, int):
            raise DslError(f"the {what} of {call.name} is a whole number written out", *_position(node))
        return node.value

    def regex(self, call: Call, i: int) -> Pattern:
        try:
            return pattern(self.option(call, i, "pattern"))
        except PatternError as error:
            raise DslError(str(error), *_position(call.args[i])) from None

    def unified(self, call: Call, nodes: tuple[Expr, ...], typed: tuple[Typed, ...]) -> DslType:
        """The type the values share (``int`` widens to ``decimal``), or an error at the first that does not fit."""
        kind = T.NULL
        for node, t in zip(nodes, typed, strict=True):
            joined = unify(kind, t.type)
            if joined is None:
                raise DslError(f"{call.name} needs values of one type: {kind} and {t.type} do not mix",
                               *_position(node))  # fmt: skip
            kind = joined
        return kind

    @staticmethod
    def typed(call: Call, kind: DslType, args: tuple[Typed, ...], weights: tuple[int, ...], option: Option = None,
              ) -> Typed:  # fmt: skip
        weight = 1 + sum(w * a.weight for w, a in zip(weights, args, strict=True))
        return Typed(call.name, kind, args, option, call.line, call.column, weight)

    # ---------------------------------------------------------------------------------------- functions

    def col(self, call: Call) -> Typed:
        self.arity(call, 1, 1)
        name = self.option(call, 0, "column name")
        kind = self.columns.get(name)
        if kind is None:
            raise DslError(f"no column {name!r} in this dataset{_hint(name, list(self.columns))}",
                           *_position(call.args[0]))  # fmt: skip
        return Typed("col", kind, (), name, call.line, call.column, 3 if kind is T.TEXT else 1)

    def lit(self, call: Call) -> Typed:
        self.arity(call, 1, 1)
        node = call.args[0]
        if not isinstance(node, Literal):
            raise DslError(
                "lit takes a value written out: text, a number, true, false or null", *_position(node)
            )
        typed = self.literal(node)
        return Typed("lit", typed.type, (), typed.option, call.line, call.column)

    def cast(self, call: Call) -> Typed:
        self.arity(call, 2, 2)
        value = self.value(call.args[0])
        node = call.args[1]
        names = ", ".join(CAST_TARGETS)
        if not isinstance(node, Name) or node.name not in CAST_TARGETS:
            raise DslError(f"cast needs a type as its second argument: {names}", *_position(node))
        target = T(node.name)
        if value.type is not T.NULL and target not in CASTS.get(value.type, frozenset({value.type})):
            raise DslError(f"cannot cast {value.type} to {target}", *_position(call))
        weight = CAST_WEIGHTS.get((value.type, target), 1)
        return self.typed(call, target, (value,), (weight,), target)

    def text_fn(self, call: Call) -> Typed:
        self.arity(call, 1, 1)
        return self.typed(call, T.TEXT, (self.arg(call, 0, TEXT),), (1,))

    def coalesce(self, call: Call) -> Typed:
        self.arity(call, 1)
        args = tuple(self.value(a) for a in call.args)
        return self.typed(call, self.unified(call, call.args, args), args, (1,) * len(args))

    def concat(self, call: Call) -> Typed:
        self.arity(call, 1)
        args = tuple(self.arg(call, i, TEXT) for i in range(len(call.args)))
        return self.typed(call, T.TEXT, args, (1,) * len(args))

    def parse_date(self, call: Call) -> Typed:
        self.arity(call, 2, 2)
        value = self.arg(call, 0, TEXT)
        try:
            fmt = date_format(self.option(call, 1, "format"))
        except ValueError as error:
            raise DslError(str(error), *_position(call.args[1])) from None
        return self.typed(call, T.DATE, (value,), (26,), fmt)

    def parse_amount(self, call: Call) -> Typed:
        self.arity(call, 2, 2)
        value = self.arg(call, 0, TEXT)
        locale = self.option(call, 1, "locale")
        if locale not in AMOUNT_LOCALES:
            raise DslError(f"unknown locale {locale!r}: use one of {', '.join(sorted(AMOUNT_LOCALES))}",
                           *_position(call.args[1]))  # fmt: skip
        return self.typed(call, T.DECIMAL, (value,), (16,), AMOUNT_LOCALES[locale])

    def to_minor(self, call: Call) -> Typed:
        self.arity(call, 2, 2)
        args = (self.arg(call, 0, NUMBER), self.arg(call, 1, TEXT))
        return self.typed(call, T.INT, args, (2, 4))

    def phone_e164(self, call: Call) -> Typed:
        self.arity(call, 2, 2)
        value = self.arg(call, 0, TEXT)
        region = self.option(call, 1, "region")
        if region.upper() not in PHONE_REGIONS:
            raise DslError(f"unknown region {region!r}: use one of {', '.join(sorted(PHONE_REGIONS))}",
                           *_position(call.args[1]))  # fmt: skip
        return self.typed(call, T.TEXT, (value,), (36,), PHONE_REGIONS[region.upper()])

    def email_norm(self, call: Call) -> Typed:
        self.arity(call, 1, 1)
        return self.typed(call, T.TEXT, (self.arg(call, 0, TEXT),), (3,))

    def hash_id(self, call: Call) -> Typed:
        self.arity(call, 1)
        args = tuple(self.arg(call, i, KEY) for i in range(len(call.args)))
        return self.typed(call, T.TEXT, args, (6,) * len(args))

    def parse_datetime(self, call: Call) -> Typed:
        self.arity(call, 2, 3)
        value = self.arg(call, 0, TEXT)
        try:
            fmt = datetime_format(self.option(call, 1, "format"))
        except ValueError as error:
            raise DslError(str(error), *_position(call.args[1])) from None
        if len(call.args) == 3:
            try:
                fmt = replace(fmt, zone=time_zone(self.option(call, 2, "time zone")))
            except ValueError as error:
                raise DslError(str(error), *_position(call.args[2])) from None
        return self.typed(call, T.TIMESTAMP, (value,), (73,), fmt)

    def excel_serial_to_date(self, call: Call) -> Typed:
        self.arity(call, 1, 1)
        value = self.arg(call, 0, SERIAL)
        return self.typed(call, T.DATE, (value,), (12 if value.type is T.TEXT else 6,))

    def from_unix(self, call: Call) -> Typed:
        self.arity(call, 1, 1)
        value = self.arg(call, 0, SERIAL)
        return self.typed(call, T.TIMESTAMP, (value,), (8 if value.type is T.TEXT else 4,))

    def local_date(self, call: Call) -> Typed:
        self.arity(call, 2, 2)
        value = self.arg(call, 0, TIMESTAMP)
        try:
            zone = time_zone(self.option(call, 1, "time zone"))
        except ValueError as error:
            raise DslError(str(error), *_position(call.args[1])) from None
        return self.typed(call, T.DATE, (value,), (1,), zone)

    def date_trunc(self, call: Call) -> Typed:
        self.arity(call, 2, 2)
        unit = self.option(call, 0, "unit").lower()
        if unit not in DATE_UNITS:
            raise DslError(
                f"unknown unit {unit!r}: use one of {', '.join(DATE_UNITS)}", *_position(call.args[0])
            )
        return self.typed(call, T.DATE, (self.arg(call, 1, DATE),), (1,), unit)

    def regex_match(self, call: Call) -> Typed:
        self.arity(call, 2, 2)
        value = self.arg(call, 0, TEXT)
        return self.typed(call, T.BOOL, (value,), (1,), self.regex(call, 1))

    def regex_extract(self, call: Call) -> Typed:
        self.arity(call, 2, 3)
        value = self.arg(call, 0, TEXT)
        found = self.regex(call, 1)
        group = 1 if found.groups else 0
        if len(call.args) == 3:
            group = self.whole(call, 2, "group")
            if not 0 <= group <= found.groups:
                raise DslError(
                    f"the pattern has groups 0 to {found.groups}, not {group}", *_position(call.args[2])
                )
        return self.typed(call, T.TEXT, (value,), (1,), Extract(found, group))

    def regex_replace(self, call: Call) -> Typed:
        self.arity(call, 3, 3)
        value = self.arg(call, 0, TEXT)
        found = self.regex(call, 1)
        node = call.args[2]
        text = "" if isinstance(node, Literal) and node.value is None else self.option(call, 2, "replacement")
        try:
            option = Replace(
                found,
                replacement(text, found.groups, postgres=False),
                replacement(text, found.groups, postgres=True),
            )
        except PatternError as error:
            message = f"{error.message} (at character {error.offset + 1} of the replacement)"
            raise DslError(message, *_position(node)) from None
        return self.typed(call, T.TEXT, (value,), (1,), option)

    def split_part(self, call: Call) -> Typed:
        self.arity(call, 3, 3)
        value = self.arg(call, 0, TEXT)
        separator = self.option(call, 1, "separator")
        if not separator:
            raise DslError("the separator of split_part is not empty", *_position(call.args[1]))
        part = self.whole(call, 2, "part number")
        if part == 0 or abs(part) > MAX_SPLIT_PART:
            raise DslError(f"parts are numbered 1 to {MAX_SPLIT_PART} from the start, -1 to -{MAX_SPLIT_PART} from "
                           "the end", *_position(call.args[2]))  # fmt: skip
        return self.typed(call, T.TEXT, (value,), (1,), Split(separator, part))

    def nullif(self, call: Call) -> Typed:
        self.arity(call, 2, 2)
        args = (self.value(call.args[0]), self.value(call.args[1]))
        return self.typed(call, self.unified(call, call.args, args), args, (1, 1))

    def map_values(self, call: Call) -> Typed:
        self.arity(call, 2, 3)
        value = self.arg(call, 0, TEXT)
        node = call.args[1]
        if not isinstance(node, Map) or not node.pairs:
            raise DslError('the second argument of map_values is a map such as {"Y": true, "N": false}',
                           *_position(node))  # fmt: skip
        seen: set[str] = set()
        literals: list[Literal] = []
        for key, item in node.pairs:
            folded = key.strip(_BLANKS).lower()
            if not folded:
                raise DslError("a map key is not blank", *_position(node))
            if folded in seen:
                raise DslError(f"the key {key!r} is written twice (case and outer spaces are ignored)",
                               *_position(node))  # fmt: skip
            seen.add(folded)
            if not isinstance(item, Literal):
                raise DslError(
                    "a map value is written out: text, a number, true, false or null", *_position(item)
                )
            literals.append(item)
        default = (self.value(call.args[2]),) if len(call.args) == 3 else ()
        values = tuple(self.literal(x) for x in literals)
        # Only nulls (values and default) make the result null, which fits a field of any type.
        kind = self.unified(call, (*literals, *call.args[2:]), values + default)
        # Empty text is null here too, as everywhere in the DSL.
        pairs = tuple(
            (key, x.value if x.value != "" else None)
            for (key, _), x in zip(node.pairs, literals, strict=True)
        )
        # The value is looked up once, and with a default also checked for null first.
        weights = (2, 1) if default else (1,)
        return self.typed(call, kind, (value, *default), weights, Choices(pairs))

    def gstin_norm(self, call: Call) -> Typed:
        self.arity(call, 1, 1)
        return self.typed(call, T.TEXT, (self.arg(call, 0, TEXT),), (45,))

    def if_(self, call: Call) -> Typed:
        self.arity(call, 3, 3)
        condition = self.arg(call, 0, BOOL)
        branches = (self.value(call.args[1]), self.value(call.args[2]))
        kind = self.unified(call, call.args[1:], branches)
        return self.typed(call, kind, (condition, *branches), (1, 1, 1))

    def is_null(self, call: Call) -> Typed:
        self.arity(call, 1, 1)
        return self.typed(call, T.BOOL, (self.value(call.args[0]),), (1,))

    def sum_cols(self, call: Call) -> Typed:
        self.arity(call, 1)
        args = tuple(self.arg(call, i, NUMBER) for i in range(len(call.args)))
        kind = T.DECIMAL if any(a.type is T.DECIMAL for a in args) else T.INT
        return self.typed(call, kind, args, (2 if kind is T.DECIMAL else 4,) * len(args))

    def lookup(self, call: Call) -> Typed:
        self.arity(call, 4, 4)
        node = call.args[0]
        if not isinstance(node, Name):
            raise DslError(
                "lookup's first argument is a lookup's name, written without quotes", *_position(node)
            )
        columns = self.lookups.get(node.name)
        if columns is None:
            raise DslError(f"no lookup {node.name!r} is declared{_hint(node.name, list(self.lookups))}",
                           *_position(node))  # fmt: skip
        names = []
        for i, what in ((1, "key column"), (3, "value column")):
            name = self.option(call, i, what)
            if name not in columns:
                raise DslError(f"no column {name!r} in {node.name}{_hint(name, list(columns))}",
                               *_position(call.args[i]))  # fmt: skip
            names.append(name)
        key = self.arg(call, 2, TEXT)
        self.hoisted += LOOKUP_WEIGHT + key.weight
        return Typed("lookup", T.TEXT, (key,), Lookup(node.name, *names), call.line, call.column, 3)


FUNCTIONS: tuple[str, ...] = tuple(sorted(_Checker({}, {}).functions))


def check(
    expr: Expr | str,
    columns: Mapping[str, DslType],
    target: DslType | None = None,
    lookups: Mapping[str, Collection[str]] | None = None,
) -> Typed:
    """Type-check an expression over a dataset's columns; with ``target``, also that it can fill such a field.
    ``lookups``: the datasets ``lookup`` may read, by alias, with their columns."""
    tree = parse(expr) if isinstance(expr, str) else expr
    checker = _Checker(columns, lookups or {})
    typed = checker.value(tree)
    if typed.weight + checker.hoisted > MAX_WEIGHT:
        raise DslError("the expression is too complex: nest fewer functions", *_position(tree))
    if target is not None and not assignable(typed.type, target):
        raise DslError(f"the expression gives {typed.type}, the field needs {target}", *_position(tree))
    return typed

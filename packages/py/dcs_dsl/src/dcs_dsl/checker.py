"""Type checker: turns a syntax tree into a typed tree, or says exactly what is wrong and where.

Columns come from the dataset's own column list; formats, locales and regions are checked against the fixed tables
in ``formats``, so everything the compiler later writes into SQL is either a quoted column name, a bound parameter
or text it builds itself from those tables.
"""

from __future__ import annotations

import difflib
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from dcs_dsl.formats import AMOUNT_LOCALES, PHONE_REGIONS, DateFormat, PhoneRegion, date_format
from dcs_dsl.syntax import Call, DslError, Expr, Literal, LiteralValue, Name, parse
from dcs_dsl.types import DslType, assignable, unify

T = DslType

# DuckDB expands the helper macros in place, so an argument used n times in a macro body is copied n times. The
# weight of an expression bounds its size after expansion; MAX_WEIGHT keeps a hostile expression from blowing up.
MAX_WEIGHT = 10_000

Option = LiteralValue | DateFormat | PhoneRegion


@dataclass(frozen=True)
class Typed:
    """A checked expression. ``option`` holds what is fixed at compile time: the column name of ``col``, the value
    of ``lit``, the target type of ``cast``, the format of ``parse_date``, whether ``parse_amount``'s locale writes
    a decimal comma, the region of ``phone_e164``."""

    fn: str
    type: DslType
    args: tuple[Typed, ...] = ()
    option: Option = None
    line: int = 0
    column: int = 0
    weight: int = 1


TEXT = frozenset({T.TEXT})
NUMBER = frozenset({T.INT, T.DECIMAL})
KEY = frozenset({T.TEXT, T.INT, T.DATE, T.BOOL})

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
    def __init__(self, columns: Mapping[str, DslType]) -> None:
        self.columns = columns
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
        }

    # ---------------------------------------------------------------------------------------- helpers

    def value(self, node: Expr) -> Typed:
        if isinstance(node, Literal):
            return self.literal(node)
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
        if (high is None and n >= low) or n == low == high:
            return
        what = f"at least {low}" if high is None else str(low)
        raise DslError(f"{call.name} takes {what} argument{'s' if low != 1 or high is None else ''}, got {n}",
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
        kind = T.NULL
        for node, typed in zip(call.args, args, strict=True):
            joined = unify(kind, typed.type)
            if joined is None:
                raise DslError(f"coalesce needs values of one type: {kind} and {typed.type} do not mix",
                               *_position(node))  # fmt: skip
            kind = joined
        return self.typed(call, kind, args, (1,) * len(args))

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


def check(expr: Expr | str, columns: Mapping[str, DslType], target: DslType | None = None) -> Typed:
    """Type-check an expression over a dataset's columns; with ``target``, also that it can fill such a field."""
    tree = parse(expr) if isinstance(expr, str) else expr
    typed = _Checker(columns).value(tree)
    if typed.weight > MAX_WEIGHT:
        raise DslError("the expression is too complex: nest fewer functions", *_position(tree))
    if target is not None and not assignable(typed.type, target):
        raise DslError(f"the expression gives {typed.type}, the field needs {target}", *_position(tree))
    return typed

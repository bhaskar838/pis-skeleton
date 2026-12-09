"""Transform DSL (SPEC §6.4): the only thing a model may write for a transform.

``parse`` reads an expression, ``check`` types it against a dataset's columns and a CBM field, and
``compile_expr`` turns it into DuckDB or Postgres SQL whose values are bound parameters. ``install`` gives the
statements that create the ``dsl_*`` helpers the SQL calls. ``FUNCTIONS`` names every function (ADR-0043, ADR-0064).
Nothing in an expression is evaluated by Python.
"""

from dcs_dsl.checker import FUNCTIONS, MAX_WEIGHT, Typed, check
from dcs_dsl.sql import DUCKDB, Compiled, Dialect, Params, compile_expr, install, postgres, to_sql
from dcs_dsl.syntax import Call, DslError, Expr, Literal, Map, Name, parse, unparse
from dcs_dsl.types import DslType, assignable, for_field

__all__ = [
    "DUCKDB",
    "FUNCTIONS",
    "MAX_WEIGHT",
    "Call",
    "Compiled",
    "Dialect",
    "DslError",
    "DslType",
    "Expr",
    "Literal",
    "Map",
    "Name",
    "Params",
    "Typed",
    "assignable",
    "check",
    "compile_expr",
    "for_field",
    "install",
    "parse",
    "postgres",
    "to_sql",
    "unparse",
]

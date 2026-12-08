"""Transform DSL (SPEC §6.4): the only thing a model may write for a transform.

``parse`` reads an expression, ``check`` types it against a dataset's columns and a CBM field, and
``compile_expr`` turns it into DuckDB or Postgres SQL whose values are bound parameters. ``install`` gives the
statements that create the ``dsl_*`` helpers the SQL calls. Nothing in an expression is evaluated by Python.
"""

from dcs_dsl.checker import MAX_WEIGHT, Typed, check
from dcs_dsl.sql import DUCKDB, Compiled, Dialect, Params, compile_expr, install, postgres, to_sql
from dcs_dsl.syntax import Call, DslError, Expr, Literal, Name, parse, unparse
from dcs_dsl.types import DslType, assignable, for_field

__all__ = [
    "DUCKDB",
    "MAX_WEIGHT",
    "Call",
    "Compiled",
    "Dialect",
    "DslError",
    "DslType",
    "Expr",
    "Literal",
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

"""Transform DSL (SPEC §6.4): the only thing a model may write for a transform.

``parse`` reads an expression, ``check`` types it against a dataset's columns and a CBM field, and
``compile_expr`` turns it into DuckDB or Postgres SQL whose values are bound parameters. ``install`` gives the
statements that create the ``dsl_*`` helpers the SQL calls. ``FUNCTIONS`` names every function (ADR-0043, ADR-0064).
``lookup`` reads another dataset through ``lookup_table`` and ``with_lookups`` (ADR-0065). ``reference`` reads what a
field that refers to another record is written as (ADR-0193). Nothing in an expression is evaluated by Python.
"""

from dcs_dsl.checker import FUNCTIONS, MAX_WEIGHT, Lookup, Typed, check
from dcs_dsl.references import Reference, key_shape, over, ref_of, reference
from dcs_dsl.sql import (
    DUCKDB,
    Compiled,
    Dialect,
    Params,
    compile_expr,
    install,
    lookup_relation,
    lookup_table,
    postgres,
    to_sql,
    with_lookups,
)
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
    "Lookup",
    "Map",
    "Name",
    "Params",
    "Reference",
    "Typed",
    "assignable",
    "check",
    "compile_expr",
    "for_field",
    "install",
    "key_shape",
    "lookup_relation",
    "lookup_table",
    "over",
    "parse",
    "postgres",
    "ref_of",
    "reference",
    "to_sql",
    "unparse",
    "with_lookups",
]

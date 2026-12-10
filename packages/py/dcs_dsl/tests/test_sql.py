"""The compiler's output: parameters for every value, quoted columns, schema-qualified helpers, nothing else."""

from __future__ import annotations

import re

import pytest

from dcs_dsl.checker import FUNCTIONS
from dcs_dsl.examples import EXAMPLES, LOOKUPS
from dcs_dsl.sql import DUCKDB, HELPERS, Params, compile_expr, install, postgres, quote_ident, quote_text
from dcs_dsl.syntax import parse
from dcs_dsl.types import DslType

T = DslType
PG = postgres("dsl_test")


def test_values_are_parameters_and_never_part_of_the_sql() -> None:
    hostile = "x'); DROP TABLE t; --"
    for dialect in (DUCKDB, PG):
        c = compile_expr(f'coalesce(col("a"), "{hostile}", "y")', dialect, {"a": T.TEXT})
        assert "DROP" not in c.sql
        assert c.params == (hostile, "y")
        assert "CAST($1 AS TEXT)" in c.sql
        assert "CAST($2 AS TEXT)" in c.sql


def test_column_names_are_quoted() -> None:
    c = compile_expr('col("a\\"b; --")', DUCKDB, {'a"b; --': T.TEXT})
    assert c.sql == 'dsl_col("a""b; --")'
    assert compile_expr('col("n")', DUCKDB, {"n": T.INT}).sql == '"n"'
    with pytest.raises(ValueError, match="NUL"):
        quote_ident("a\x00")


def test_postgres_calls_helpers_in_their_schema() -> None:
    c = compile_expr('email_norm(trim(col("a")))', PG, {"a": T.TEXT})
    assert c.sql == '"dsl_test".dsl_email("dsl_test".dsl_trim("dsl_test".dsl_col("a")))'
    assert compile_expr('lower(col("a"))', DUCKDB, {"a": T.TEXT}).sql == 'lower(dsl_col("a"))'


@pytest.mark.parametrize("schema", ["", "Tenant", "a-b", "a b", 'x"', "a" * 64, "1a"])
def test_postgres_schema_names_are_checked(schema: str) -> None:
    with pytest.raises(ValueError, match="not a schema name"):
        postgres(schema)


def test_text_constants_have_no_nul_or_backslash() -> None:
    assert quote_text("it's") == "'it''s'"
    for bad in ("a\x00", "a\\b"):
        with pytest.raises(ValueError, match="no NUL or backslash"):
            quote_text(bad)


def test_a_target_widens_ints_and_types_nulls() -> None:
    assert (
        compile_expr('col("n")', DUCKDB, {"n": T.INT}, target=T.DECIMAL).sql == 'CAST("n" AS DECIMAL(38,10))'
    )
    c = compile_expr("null", DUCKDB, {}, target=T.DATE)
    assert (c.sql, c.type) == ("CAST(NULL AS DATE)", T.DATE)
    c = compile_expr("null", DUCKDB, {})
    assert (c.sql, c.type) == ("CAST(NULL AS TEXT)", T.TEXT)
    assert compile_expr('lit("")', DUCKDB, {}).sql == "CAST(NULL AS TEXT)"
    assert (
        compile_expr("lit(2)", DUCKDB, {}, target=T.DECIMAL).sql
        == "CAST(CAST($1 AS BIGINT) AS DECIMAL(38,10))"
    )


def test_expressions_of_one_statement_share_parameters() -> None:
    params = Params()
    first = compile_expr('coalesce(col("a"), "x")', DUCKDB, {"a": T.TEXT}, params=params)
    second = compile_expr("lit(7)", DUCKDB, {}, params=params)
    assert "$1" in first.sql
    assert second.sql == "CAST($2 AS BIGINT)"
    assert params.values == ["x", 7]
    assert second.params == ("x", 7)


def test_a_parsed_tree_compiles_like_its_source() -> None:
    source = 'phone_e164(col("a"), "IN")'
    assert compile_expr(parse(source), DUCKDB, {"a": T.TEXT}) == compile_expr(source, DUCKDB, {"a": T.TEXT})


def test_formats_become_constants_built_from_the_fixed_tables() -> None:
    sql = compile_expr('parse_date(col("a"), "%d-%b-%y")', DUCKDB, {"a": T.TEXT}).sql
    assert sql.startswith('dsl_parse_date(dsl_col("a"), \'^([0-9]{1,2})-(jan|feb|')
    assert sql.endswith("', 3, 2, 1, true, true)")
    sql = compile_expr('phone_e164(col("a"), "in")', DUCKDB, {"a": T.TEXT}).sql
    assert sql == "dsl_phone(dsl_col(\"a\"), '91', 10, 10, '0')"
    assert compile_expr('parse_amount(col("a"), "de_DE")', DUCKDB, {"a": T.TEXT}).sql.endswith(", true)")


def test_every_example_compiles_in_both_dialects() -> None:
    for example in EXAMPLES:
        columns = dict.fromkeys(example.row, T.TEXT)
        for dialect in (DUCKDB, PG):
            assert compile_expr(example.expr, dialect, columns, lookups=LOOKUPS).sql


def test_helpers_are_installed_in_dependency_order() -> None:
    defined: set[str] = set()
    for helper in HELPERS:
        body = helper.body(DUCKDB)
        called = set(re.findall(r"\bdsl_([a-z0-9_]+)\(", body))
        assert called <= defined, f"dsl_{helper.name} calls {called - defined} before they exist"
        assert ";" not in body
        assert "--" not in body
        defined.add(helper.name)
    assert len(defined) == len(HELPERS)


def test_install_statements() -> None:
    duck = install(DUCKDB)
    pg = install(PG)
    assert len(duck) == len(pg) == len(HELPERS)
    assert duck[0] == (
        "CREATE OR REPLACE TEMP MACRO dsl_col(s) AS CASE WHEN trim(s, "
        "(chr(32) || chr(9) || chr(10) || chr(13) || chr(160))) = '' THEN NULL ELSE s END"
    )
    assert pg[0] == (
        'CREATE OR REPLACE FUNCTION "dsl_test".dsl_col(s text) RETURNS text LANGUAGE sql IMMUTABLE PARALLEL SAFE '
        "RETURN CASE WHEN btrim(s, (chr(32) || chr(9) || chr(10) || chr(13) || chr(160))) = '' THEN NULL ELSE s END"
    )
    assert all(s.startswith('CREATE OR REPLACE FUNCTION "dsl_test".dsl_') for s in pg)
    assert all("TRY_CAST" not in s and "regexp_extract" not in s and "lambda" not in s for s in pg)
    assert any("TRY_CAST" in s for s in duck)


def test_patterns_are_parameters_in_their_canonical_form() -> None:
    c = compile_expr(r'regex_match(col("a"), "^inv-\\d+$")', DUCKDB, {"a": T.TEXT})
    assert c.sql == 'regexp_matches(dsl_col("a"), CAST($1 AS TEXT))'
    assert c.params == ("^inv-[0-9]+$",)
    c = compile_expr(r'regex_extract(col("a"), "(?i)inv-(\\d+)")', PG, {"a": T.TEXT})
    assert c.params == ("(?i)(inv-([0-9]+))",)  # the whole match is group 1, so the pattern's first is 2
    assert c.sql.endswith("CAST($1 AS TEXT)))[2], ''), '')")


def test_each_engine_gets_its_own_replacement() -> None:
    source = r'regex_replace(col("a"), "(\\d+)-(\\d+)", "\\2/\\1 (\\0)")'
    assert compile_expr(source, DUCKDB, {"a": T.TEXT}).params == ("([0-9]+)-([0-9]+)", r"\2/\1 (\0)")
    assert compile_expr(source, PG, {"a": T.TEXT}).params == ("([0-9]+)-([0-9]+)", r"\2/\1 (\&)")


def test_duckdb_looks_a_value_up_once_and_postgres_keeps_its_case() -> None:
    """DuckDB copies a simple CASE's operand into every branch; a list lookup reads it once (ADR-0064 §6)."""
    source = 'map_values(col("a"), {"Y": true, "N": false})'
    duck = compile_expr(source, DUCKDB, {"a": T.TEXT}).sql
    assert duck.count('dsl_col("a")') == 1
    assert duck.startswith("[CAST($2 AS BOOLEAN), CAST($4 AS BOOLEAN)][list_position([")
    pg = compile_expr(source, PG, {"a": T.TEXT}).sql
    assert pg.startswith('CASE lower("dsl_test".dsl_trim("dsl_test".dsl_col("a"))) WHEN lower(')
    with_default = compile_expr('map_values(col("a"), {"Y": true}, false)', DUCKDB, {"a": T.TEXT}).sql
    assert with_default.count('dsl_col("a")') == 2  # once for the null check, once looked up
    assert "coalesce(list_position(" in with_default
    bool_macro = next(s for s in install(DUCKDB) if s.startswith("CREATE OR REPLACE TEMP MACRO dsl_bool("))
    assert bool_macro.count("dsl_trim(s)") == 1
    bool_function = next(s for s in install(PG) if '"dsl_test".dsl_bool(' in s.split(" RETURNS ")[0])
    assert 'CASE lower("dsl_test".dsl_trim(s)) WHEN ' in bool_function


def test_every_function_has_examples() -> None:
    used = {name for example in EXAMPLES for name in re.findall(r"\b([a-z_0-9]+)\(", example.expr)}
    assert set(FUNCTIONS) <= used, set(FUNCTIONS) - used


def test_timestamps_and_dates_build_their_constants_from_the_tables() -> None:
    sql = compile_expr(
        'parse_datetime(col("a"), "%d/%m/%Y %H:%M", "asia/kolkata")', DUCKDB, {"a": T.TEXT}
    ).sql
    assert sql.endswith(", 3, 2, 1, 4, 5, 6, 7, 8, 9, false, false, 'Asia/Kolkata')")
    sql = compile_expr('date_trunc("Week", col("d"))', PG, {"d": T.DATE}).sql
    assert sql == "CAST(date_trunc('week', CAST(\"d\" AS TIMESTAMP)) AS DATE)"

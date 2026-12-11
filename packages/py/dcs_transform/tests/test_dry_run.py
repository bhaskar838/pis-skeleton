"""The dry run (P2-T7, ADR-0062): a spec run over the first sample rows, counted and checked; nothing is written."""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pyarrow.parquet as pq
import pytest

from dcs_transform import TransformError
from dcs_transform.dry_run import ASSERTIONS, SAMPLE_ROWS, DryRun, dry_run, rows_in, sample


def run_on(
    bronze: Any,
    compile_for: Any,
    spec: dict[str, Any],
    rows: Sequence[Sequence[str | None]],
    columns: Sequence[str],
    **options: Any,
) -> DryRun:
    folder, parts = bronze(columns, rows)
    out = folder / "sample.parquet"
    sample(parts, out)
    return dry_run(compile_for(spec, columns), out, folder, **options)


def failed(result: DryRun) -> dict[str, tuple[str, ...]]:
    return {a.name: a.reasons for a in result.assertions if not a.passed}


def member(key: str, fee: str, dob: str = "05/08/1990", hidden: str | None = None) -> tuple[str | None, ...]:
    return (key, f"member {key}", "98123 45678", dob, "Gold", fee, "North", None, hidden)


def test_the_members_sheet_fails_where_it_should(
    bronze: Any, compile_for: Any, members_spec: dict[str, Any], members: Any
) -> None:
    result = run_on(bronze, compile_for, members_spec, members.rows, members.columns)
    assert (result.sample_rows, result.passed) == (6, False)
    person, membership = result.entities
    assert (person.entity, person.rows, person.loaded) == (
        "person",
        5,
        1,
    )  # the hidden total row is filtered out
    assert person.reasons == {"duplicate_key": 1, "missing_key": 1, "unreadable:date_of_birth": 2}
    assert (membership.entity, membership.rows) == (
        "membership",
        4,
    )  # the member without a plan or fee has none
    [fee] = membership.totals
    assert (fee.read, fee.loaded, fee.total_row) == (360_000, 100_000, None)  # paise
    assert failed(result) == {
        "values_parse": (
            "person.date_of_birth: 2 of 4 values parse (50.0 %)",
            "membership.fee_minor: 3 of 4 values parse (75.0 %)",
        ),
        "keys_unique": ("1 row without a source key", "1 row with the source key of a later row"),
        "rows_load": ("1 of 5 rows load (20.0 %); the rest would be quarantined",),
        "totals_reconcile": ("membership.fee_minor: the loaded rows carry 27.8 % of the amount",),
    }
    assert [a.name for a in result.assertions] == list(ASSERTIONS)


def test_a_clean_sheet_passes(
    bronze: Any, compile_for: Any, members_spec: dict[str, Any], members: Any
) -> None:
    rows = [member(f"M{i}", f"{i},000.50") for i in range(1, 51)]
    result = run_on(bronze, compile_for, members_spec, rows, members.columns)
    assert result.passed and not failed(result)
    assert (result.sample_rows, result.entities[0].loaded, result.entities[1].loaded) == (50, 50, 50)
    assert result.preview == ()  # only when asked for


def test_a_total_row_is_found(
    bronze: Any, compile_for: Any, members_spec: dict[str, Any], members: Any
) -> None:
    """A grand total loaded as data counts every amount twice; a row filter drops it (P2-T6b proposes one)."""
    rows = [member(f"M{i}", f"{i}00") for i in range(1, 6)] + [member("TOTAL", "1500", hidden="yes")]
    filtered = run_on(bronze, compile_for, members_spec, rows, members.columns)
    assert filtered.passed
    del members_spec["row_filters"]
    result = run_on(bronze, compile_for, members_spec, rows, members.columns)
    assert result.entities[1].totals[0].total_row == 6
    assert failed(result) == {
        "totals_reconcile": ("membership.fee_minor: row 6 is the total of the others; filter it out",)
    }
    # three amounts can add up by chance (100 + 200 = 300), and a total is the first or the last row
    few = run_on(bronze, compile_for, members_spec, [*rows[:2], member("M3", "300")], members.columns)
    middle = [*rows[:2], member("M9", "1500"), *rows[2:5]]  # 1,500 is the other five's sum, but in the middle
    assert few.passed and run_on(bronze, compile_for, members_spec, middle, members.columns).passed


def test_the_threshold_is_the_callers(
    bronze: Any, compile_for: Any, members_spec: dict[str, Any], members: Any
) -> None:
    rows = [member(f"M{i}", "100") for i in range(1, 50)] + [member("M50", "100", dob="1990-08-05")]
    assert run_on(
        bronze, compile_for, members_spec, rows, members.columns
    ).passed  # 49 of 50 dates parse: 98 %
    strict = run_on(bronze, compile_for, members_spec, rows, members.columns, threshold=0.99)
    assert set(failed(strict)) == {"values_parse", "rows_load"}


def test_row_filters_that_leave_nothing_fail(
    bronze: Any, compile_for: Any, members_spec: dict[str, Any], members: Any
) -> None:
    rows = [member("M1", "100", hidden="yes"), member("M2", "200", hidden="yes")]
    result = run_on(bronze, compile_for, members_spec, rows, members.columns)
    assert failed(result) == {"rows_load": ("the row filters leave none of the 2 sample rows",)}


def test_the_summary_carries_no_values(
    bronze: Any, compile_for: Any, members_spec: dict[str, Any], members: Any
) -> None:
    """What a workflow passes on and a version keeps has counts and names; the preview, for the workbench, has the
    values before and after."""
    result = run_on(bronze, compile_for, members_spec, members.rows, members.columns, preview=3)
    text = json.dumps(result.summary())
    for value in ("asha", "98123", "1990", "2,500", "Gold", "North"):
        assert value not in text
    first = result.preview[0]
    assert (first.row_no, first.before["Name"], first.before["DOB"]) == (1, "  asha rao ", "05/08/1990")
    assert first.after == {
        "full_name": "Asha Rao",
        "phone_e164": "+919812345678",
        "date_of_birth": "1990-08-05",
    }
    assert first.reasons == ("duplicate_key",)
    assert "__dcs_row_number" not in first.before
    assert [p.row_no for p in result.preview] == [1, 2, 3]


def test_the_preview_shows_protected_fields_as_core_would_hold_them(
    bronze: Any, compile_for: Any, members: Any, keys: Any
) -> None:
    """§8.6, ADR-0069: a secret's last characters and an employee's pseudonyms; keyed IDs need the keys."""
    from dcs_transform.protect import pseudonym

    spec = {
        "mapping_spec_version": "1.0",
        "dataset_id": "0b9e6c1a-4f2d-4c1e-9a7b-3d5e8f1a2b3c",
        "target_entity": "employee",
        "version": 1,
        "status": "AUTO_ACCEPTED",
        "source_pk": 'trim(col("Member ID"))',
        "fields": {
            "full_name": {"expr": 'title(trim(col("Name")))'},
            "hired_on": {"expr": 'parse_date(col("DOB"), "%d/%m/%Y")'},
        },
        "provenance": {"proposer": "rules:v1"},
    }
    with pytest.raises(TransformError, match="its IDs are keyed"):
        run_on(bronze, compile_for, spec, members.rows, members.columns, preview=1)
    result = run_on(bronze, compile_for, spec, members.rows, members.columns, preview=1, keys=keys)
    assert result.preview[0].after == {
        "full_name": pseudonym(keys, "employee.full_name", "Asha Rao"),
        "hired_on": "1990-08-05",
    }
    assert "asha" not in json.dumps(result.summary()).lower()
    secret = spec | {
        "target_entity": "identifier",
        "fields": {"scheme": {"expr": '"bank_account"'}, "secret_value": {"expr": 'col("Mobile No")'}},
    }
    result = run_on(bronze, compile_for, secret, members.rows, members.columns, preview=1)
    assert result.preview[0].after == {"scheme": "bank_account", "secret_value": "5678"}


def test_the_sample_is_the_first_rows_in_order(tmp_path: Path, write_parts: Any, members: Any) -> None:
    rows = [member(f"M{i}", "1") for i in range(1, 11)]
    parts = write_parts(tmp_path / "parts", members.columns, rows, parts=3)
    assert sample(parts, tmp_path / "five.parquet", rows=5) == 5
    numbers = pq.read_table(tmp_path / "five.parquet").column("__dcs_row_number").to_pylist()
    assert numbers == [1, 2, 3, 4, 5]
    assert sample(parts, tmp_path / "all.parquet") == 10 < SAMPLE_ROWS
    with pytest.raises(ValueError, match="no Bronze parts"):
        sample([], tmp_path / "none.parquet")
    assert [rows_in(p) for p in parts] == [4, 4, 2]  # the worker copies parts until they hold the sample


def test_a_draft_runs_and_duckdb_failures_name_no_values(
    tmp_path: Path, compile_for: Any, members_spec: dict[str, Any], members: Any
) -> None:
    """A dry run compiles a version of any status (``trial``); a file DuckDB cannot read fails as a
    ``TransformError`` that names the error's class only."""
    draft = {**members_spec, "status": "DRAFT"}
    with pytest.raises(TransformError, match="only an accepted spec loads"):
        compile_for(draft, members.columns)
    compiled = compile_for(draft, members.columns, trial=True)
    broken = tmp_path / "sample.parquet"
    broken.write_text("member M1, not Parquet")
    with pytest.raises(TransformError) as caught:
        dry_run(compiled, broken, tmp_path)
    [problem] = caught.value.problems
    assert problem.startswith("the dry run failed (") and "M1" not in problem


def test_a_blank_amount_next_to_its_currency_is_no_amount(bronze: Any, compile_for: Any) -> None:
    """A failed payment has no fee, while its currency is there: the fee is empty, not unreadable (values_in)."""
    columns = ["id", "created_at", "amount", "fee", "currency"]
    spec = {
        "mapping_spec_version": "1.0",
        "dataset_id": "0b9e6c1a-4f2d-4c1e-9a7b-3d5e8f1a2b3c",
        "target_entity": "payment",
        "version": 1,
        "status": "AUTO_ACCEPTED",
        "source_pk": 'trim(col("id"))',
        "fields": {
            "paid_at": {"expr": 'parse_datetime(col("created_at"), "%d/%m/%Y %H:%M", "Asia/Kolkata")'},
            "currency": {"expr": 'upper(trim(col("currency")))'},
            "amount_minor": {
                "expr": 'to_minor(parse_amount(col("amount"), "en_IN"), upper(trim(col("currency"))))'
            },
            "fee_minor": {
                "expr": 'to_minor(parse_amount(col("fee"), "en_IN"), upper(trim(col("currency"))))'
            },
        },
        "provenance": {"proposer": "rules:v1"},
    }
    rows = [(f"pay_{i}", "07/01/2025 16:49", "2499.00", "49.98" if i % 2 else "", "INR") for i in range(10)]
    # a fee that is there and does not parse
    rows.append(("pay_x", "07/01/2025 16:49", "2499.00", "n/a", "INR"))
    result = run_on(bronze, compile_for, spec, rows, columns)
    [payment] = result.entities
    assert (payment.rows, payment.loaded, payment.reasons) == (11, 10, {"unreadable:fee_minor": 1})
    fee = next(f for f in payment.fields if f.field == "fee_minor")
    assert (fee.present, fee.misfits) == (6, 1)  # five fees and "n/a"; the blank ones are not counted

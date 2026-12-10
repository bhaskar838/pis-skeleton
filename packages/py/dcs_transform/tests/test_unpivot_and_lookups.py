"""A v2 spec's unpivot and lookups (ADR-0065): wide columns become rows, and lookups read another dataset."""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from dcs_transform import duck
from dcs_transform.compiler import POSITION, TransformError

if TYPE_CHECKING:
    from conftest import AdSpend


def test_wide_columns_become_rows(ad_spend: AdSpend, bronze: Any, compile_for: Any, run: Any) -> None:
    (plan,) = compile_for(ad_spend.spec(), ad_spend.columns).entities
    assert [f.name for f in plan.fields] == ["date", "currency", "spend_minor"]
    assert plan.attribute_keys == (
        "campaign",
        "Notes",
    )  # Notes is read by nothing: kept; the days are now rows
    workdir, files = bronze(ad_spend.columns, ad_spend.rows)
    rows = run(plan, workdir, files)
    # one row per source row and day with a value; blank cells and the filtered total leave none
    seen = [(r["attr_values"][0], r["v_date"].isoformat(), r["v_spend_minor"], r["reasons"]) for r in rows]
    assert seen == [
        ("Diwali", "2024-04-01", 100000, []),
        ("Diwali", "2024-06-01", 25050, []),
        ("Brand", "2024-05-01", 30000, []),
        ("Brand", "2024-06-01", None, ["unreadable:spend_minor"]),
    ]
    assert [r["row_no"] for r in rows] == [1, 1, 2, 2]  # the source row each came from
    assert [r["locator"] for r in rows] == [
        json.dumps({"row": 2}) + ',column="2024-04-01"',
        json.dumps({"row": 2}) + ',column="2024-06-01"',
        json.dumps({"row": 3}) + ',column="2024-05-01"',
        json.dumps({"row": 3}) + ',column="2024-06-01"',
    ]
    assert len({r["source_pk"] for r in rows}) == 4 and len({r["id"] for r in rows}) == 4
    assert rows[0]["attr_values"] == ["Diwali", "festive"]
    assert rows[3]["shown"] == ["2024-06-01", "INR", "abc"]


def test_a_later_column_of_the_same_key_wins(
    ad_spend: AdSpend, bronze: Any, compile_for: Any, run: Any
) -> None:
    """Two columns whose headers give one key: as with two rows, the later wins (by row, then by column)."""
    spec = ad_spend.spec()
    spec["source_pk"] = 'concat(col("Campaign"), regex_extract(col("Day"), "^[0-9]{4}"))'  # one key a year
    (plan,) = compile_for(spec, ad_spend.columns).entities
    workdir, files = bronze(ad_spend.columns, ad_spend.rows[:1])
    rows = run(plan, workdir, files)
    assert [(r["v_spend_minor"], r["reasons"]) for r in rows] == [(100000, ["duplicate_key"]), (25050, [])]


def test_an_unpivot_whose_cells_are_all_blank_gives_no_rows(
    ad_spend: AdSpend, bronze: Any, compile_for: Any, run: Any
) -> None:
    (plan,) = compile_for(ad_spend.spec(), ad_spend.columns).entities
    workdir, files = bronze(ad_spend.columns, [("Quiet", " ", None, "", None)])
    assert run(plan, workdir, files) == []


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        (
            {"columns": ["2024-04-01", "2024-05-01", "2024-07-01"]},
            "/unpivot/columns/2: no such column in this dataset",
        ),
        ({"name": "notes"}, "/unpivot/name: the dataset has a column of this name"),
        ({"value": "Campaign"}, "/unpivot/value: the dataset has a column of this name"),
        ({"name": "__DCS_day"}, "/unpivot/name: names starting with __dcs_ are reserved"),
        ({"name": "Date"}, "/source_pk: reads no unpivot name column"),
    ],
)
def test_unpivots_that_do_not_fit_the_dataset(
    ad_spend: AdSpend, compile_for: Any, change: dict[str, Any], problem: str
) -> None:
    spec = ad_spend.spec()
    spec["unpivot"].update(change)
    with pytest.raises(TransformError) as caught:
        compile_for(spec, ad_spend.columns)
    assert any(p.startswith(problem) for p in caught.value.problems), caught.value.problems


def test_the_unpivoted_columns_are_no_longer_columns(ad_spend: AdSpend, compile_for: Any) -> None:
    spec = ad_spend.spec()
    spec["fields"]["attributes.april"] = {"expr": 'col("2024-04-01")'}
    with pytest.raises(TransformError) as caught:
        compile_for(spec, ad_spend.columns)
    assert caught.value.problems == [
        "/fields/attributes.april: no column '2024-04-01' in this dataset (line 1, column 5)"
    ]


def test_lookups_read_another_dataset(
    ad_spend: AdSpend, tmp_path: Path, bronze: Any, compile_for: Any, run: Any, write_parts: Any
) -> None:
    columns = {ad_spend.campaigns: [*ad_spend.campaign_columns, "__dcs_row_number", "__dcs_source_locator"]}
    compiled = compile_for(ad_spend.with_lookups(ad_spend.spec()), ad_spend.columns, lookups=columns)
    (plan,) = compiled.entities
    assert compiled.lookup_datasets == (ad_spend.campaigns,)
    assert len(compiled.lookups) == 2  # Name -> Currency and Name -> Channel
    assert all(
        lk.dataset_id == ad_spend.campaigns and "read_parquet($1)" in lk.sql for lk in compiled.lookups
    )
    assert compiled.document()["lookups"] == [
        {"relation": lk.relation, "dataset_id": ad_spend.campaigns, "sql": lk.sql} for lk in compiled.lookups
    ]
    workdir, files = bronze(ad_spend.columns, ad_spend.rows)
    lookups = {
        ad_spend.campaigns: write_parts(
            tmp_path / "campaigns", ad_spend.campaign_columns, ad_spend.campaign_rows
        )
    }
    rows = run(plan, workdir, files, compiled, lookups)
    seen = [(r["attr_values"][0], r["v_currency"], r["attr_values"][1], r["reasons"]) for r in rows]
    assert seen == [
        ("Diwali", "INR", "META", []),  # " Diwali " matches: keys are trimmed
        ("Diwali", "INR", "META", []),
        ("Brand", "USD", None, []),  # two rows of Brand disagree on the channel: no channel
        ("Brand", "USD", None, ["unreadable:spend_minor"]),
    ]
    assert plan.attribute_keys == ("campaign", "channel", "Notes")


def test_a_lookup_value_that_does_not_fit_its_field_is_quarantined(
    ad_spend: AdSpend, tmp_path: Path, bronze: Any, compile_for: Any, run: Any, write_parts: Any
) -> None:
    columns = {ad_spend.campaigns: ad_spend.campaign_columns}
    compiled = compile_for(ad_spend.with_lookups(ad_spend.spec()), ad_spend.columns, lookups=columns)
    workdir, files = bronze(ad_spend.columns, ad_spend.rows[:1])
    lookups = {
        ad_spend.campaigns: write_parts(
            tmp_path / "campaigns", ad_spend.campaign_columns, [("Diwali", "Meta", "rupees")]
        )
    }
    rows = run(compiled.entities[0], workdir, files, compiled, lookups)
    assert {tuple(r["reasons"]) for r in rows} == {("not_allowed:currency",)}


def test_lookups_whose_dataset_is_not_there_are_refused(ad_spend: AdSpend, compile_for: Any) -> None:
    with pytest.raises(TransformError) as caught:
        compile_for(ad_spend.with_lookups(ad_spend.spec()), ad_spend.columns, lookups={})
    assert caught.value.problems[0] == "/lookups/campaigns/dataset_id: no committed dataset of this tenant"
    spec = ad_spend.spec()
    spec["fields"]["attributes.channel"] = {"expr": 'lookup(campaigns, "Name", col("Campaign"), "Channel")'}
    with pytest.raises(TransformError) as caught:
        compile_for(spec, ad_spend.columns)
    assert caught.value.problems == [
        "/fields/attributes.channel: no lookup 'campaigns' is declared (line 1, column 8)"
    ]


def test_staging_needs_each_lookups_bronze(ad_spend: AdSpend, tmp_path: Path, compile_for: Any) -> None:
    compiled = compile_for(
        ad_spend.with_lookups(ad_spend.spec()),
        ad_spend.columns,
        lookups={ad_spend.campaigns: ad_spend.campaign_columns},
    )
    con = duck.connect(tmp_path, threads=1, memory_mb=128)
    try:
        with pytest.raises(TransformError, match="no Bronze parts of the dataset"):
            compiled.stage_lookups(con, {})
    finally:
        con.close()


def test_a_spec_without_them_compiles_as_before(
    ad_spend: AdSpend, compile_for: Any, members_spec: dict[str, Any]
) -> None:
    compiled = compile_for(members_spec)
    assert compiled.lookups == () and "lookups" not in compiled.document()
    for plan in compiled.entities:
        assert "turned AS" not in plan.sql and "looked AS" not in plan.sql and POSITION not in plan.sql

"""Tool Fixture v1: the schema the package ships, what it checks beyond the schema, and loading fixtures."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from dcs_contracts import tool_fixture as tf
from dcs_contracts.tool_fixture import ToolFixtureError, dumps, fixture_errors, load_fixture, shipped

ROOT = Path(__file__).resolve().parents[4]


def test_the_shipped_schema_is_the_contract() -> None:
    shipped_schema = Path(tf.__file__).parent / "schemas" / tf.SCHEMA_FILE
    assert shipped_schema.read_bytes() == (ROOT / "contracts" / tf.SCHEMA_FILE).read_bytes(), (
        "run make codegen"
    )


@pytest.fixture
def empty() -> dict[str, Any]:
    doc = dict(load_fixture("empty"))
    doc.pop("path")
    return copy.deepcopy(doc)


def test_empty_is_shipped_and_keeps_to_the_contract(empty: dict[str, Any]) -> None:
    assert "empty" in shipped()
    assert fixture_errors(empty) == []
    assert empty["rows"] == {} and "party" in empty["views"]
    assert tf.entities(empty) == set(empty["drp"]["entities"])  # type: ignore[arg-type]


@pytest.mark.parametrize("name", shipped())
def test_each_shipped_file_is_its_dump(name: str) -> None:
    fixture = dict(load_fixture(name))
    fixture.pop("path")
    file = Path(tf.__file__).parent / tf.FIXTURES_DIR / f"{name}.json"
    assert file.read_text(encoding="utf-8") == dumps(fixture)


def test_a_dump_reads_back_as_the_fixture(empty: dict[str, Any]) -> None:
    width = len(empty["views"]["party"])
    doc = {**empty, "rows": {"party": [[None] * width, ["x"] * width]}}
    assert json.loads(dumps(doc)) == doc


def test_rows_must_belong_to_a_view_and_be_as_long_as_it(empty: dict[str, Any]) -> None:
    width = len(empty["views"]["party"])
    empty["rows"] = {"party": [[None] * width, [None] * (width - 1)], "no_such_view": [[1]]}
    assert fixture_errors(empty) == [
        "/rows/no_such_view: unknown view",
        "/rows/party/1: not as long as the view",
    ]


def test_types_are_an_allowlist_and_names_are_identifiers(empty: dict[str, Any]) -> None:
    empty["views"]["party"][0] = ["id", "uuid; DROP TABLE x"]
    empty["views"]["Party; --"] = [["id", "uuid"]]
    errors = fixture_errors(empty)
    assert "/views/party/0/1: pattern" in errors
    assert any(e.startswith("/views: ") for e in errors)  # the bad name


def test_a_column_twice_and_a_drp_of_another_version(empty: dict[str, Any]) -> None:
    empty["views"]["party"].append(list(empty["views"]["party"][0]))
    assert fixture_errors(empty) == ["/views/party: a column twice"]
    empty["views"]["party"].pop()
    empty["drp"]["cbm_version"] = "9.9"
    assert fixture_errors(empty) == ["/drp/cbm_version: not the fixture's"]
    del empty["drp"]["domains"]
    assert fixture_errors(empty) == ["/drp: required"]


def test_loading_by_path_and_what_it_refuses(tmp_path: Path, empty: dict[str, Any]) -> None:
    good = tmp_path / "mine.json"
    good.write_text(json.dumps({**empty, "name": "mine"}), encoding="utf-8")
    assert load_fixture(str(good))["name"] == "mine"
    with pytest.raises(FileNotFoundError):
        load_fixture("no_such_fixture")
    with pytest.raises(FileNotFoundError):
        load_fixture(str(tmp_path / "missing.json"))
    bad = tmp_path / "bad.json"
    bad.write_text("{", encoding="utf-8")
    with pytest.raises(ToolFixtureError) as err:
        load_fixture(str(bad))
    assert err.value.errors == ["/: not JSON"]
    bad.write_text(json.dumps({**empty, "fixture_version": "2.0"}), encoding="utf-8")
    with pytest.raises(ToolFixtureError) as err:
        load_fixture(str(bad))
    assert err.value.errors == ["/fixture_version: const"]

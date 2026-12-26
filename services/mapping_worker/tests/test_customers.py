"""Members are customers (P3-T4c): a row that creates a person and a membership also creates the party the
membership is sold to, first seen at midnight of the membership's start in the organisation's time zone."""

from __future__ import annotations

import dataclasses
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import duckdb
import pytest

from dcs_cbm.model import EntityDef
from dcs_contracts.mapping_spec import mapping_spec_errors
from dcs_dsl import DUCKDB, DslType, compile_expr, install
from mapping_worker.classify import classify
from mapping_worker.customers import customers, first_seen
from mapping_worker.facts import Dataset, Locale
from mapping_worker.proposal import FieldProposal, Proposal
from mapping_worker.rules import draft
from mapping_worker.spec import choose

ZONE = "Asia/Kolkata"
LINK = "ref(party)"


@pytest.fixture
def rules(members: Dataset, entities: dict[str, EntityDef], india: Locale) -> Proposal:
    proposal = draft(classify(members, entities), members, entities, india)
    assert proposal is not None and (proposal.target, proposal.children) == ("person", ("membership",))
    return proposal


@pytest.fixture
def columns(members: Dataset) -> list[str]:
    return [c.name for c in members.columns]


@pytest.fixture(scope="module")
def duck() -> Iterator[duckdb.DuckDBPyConnection]:
    con = duckdb.connect()
    for statement in install(DUCKDB):
        con.execute(statement)
    yield con
    con.close()


def test_a_member_row_creates_its_party(
    rules: Proposal, entities: dict[str, EntityDef], columns: list[str]
) -> None:
    found = customers(rules, entities, columns, ZONE)
    assert found is not None and found.children == ("membership", "party")
    party = found.fields["party"]
    assert party["type"] == FieldProposal('lit("b2c")', 1.0)
    assert party["name"] == rules.fields["person"]["full_name"]
    start = rules.fields["membership"]["start_date"]
    assert start.expr == 'parse_date(col("joined"), "%d/%m/%Y")'
    assert party["first_seen_at"] == FieldProposal(
        f'parse_datetime(col("joined"), "%d/%m/%Y", "{ZONE}")', start.confidence
    )
    assert found.fields["person"]["party_id"].expr == LINK
    assert found.fields["membership"]["party_id"].expr == LINK
    assert found.notes == rules.notes  # the spec shows the party: nothing was left out or doubted
    assert {k: v for k, v in found.fields["person"].items() if k != "party_id"} == dict(
        rules.fields["person"]
    )


def test_the_chosen_spec_creates_the_party_and_still_loads(
    rules: Proposal, members: Dataset, entities: dict[str, EntityDef], dictionary: dict[str, Any]
) -> None:
    model = dataclasses.replace(rules, proposer="llm:zai.glm-5:map_fields@v4")
    ctx: dict[str, Any] = {
        "version": 1,
        "threshold": 0.9,
        "tenant_id": "org_test",
        "entities": entities,
        "dictionary": dictionary,
    }
    for proposal in (model, None):  # the model's answer, and the rules alone
        decision = choose(proposal, rules, members, zone=ZONE, **ctx)
        assert decision is not None and decision.status == "AUTO_ACCEPTED", decision and decision.problems
        doc = decision.document
        assert mapping_spec_errors(doc) == []
        assert doc["also_creates"] == ["membership", "party"]
        assert doc["child_mappings"]["party"]["fields"]["type"]["expr"] == 'lit("b2c")'
        assert doc["fields"]["party_id"]["expr"] == LINK


def test_a_link_the_proposal_already_has_is_kept(
    rules: Proposal, entities: dict[str, EntityDef], columns: list[str]
) -> None:
    own = FieldProposal('hash_id(col("member_id"))', 0.9)
    linked = dataclasses.replace(
        rules, fields={**rules.fields, "person": {**rules.fields["person"], "party_id": own}}
    )
    found = customers(linked, entities, columns, ZONE)
    assert found is not None
    assert found.fields["person"]["party_id"] == own
    assert found.fields["membership"]["party_id"].expr == LINK


def test_without_a_name_or_a_start_the_party_has_its_type(
    rules: Proposal, entities: dict[str, EntityDef], columns: list[str]
) -> None:
    person = {k: v for k, v in rules.fields["person"].items() if k != "full_name"}
    membership = {k: v for k, v in rules.fields["membership"].items() if k != "start_date"}
    bare = dataclasses.replace(rules, fields={"person": person, "membership": membership})
    found = customers(bare, entities, columns, None)
    assert found is not None and set(found.fields["party"]) == {"type"}


@pytest.mark.parametrize(
    "change",
    [
        pytest.param(lambda p: dataclasses.replace(p, target="party"), id="not a person"),
        pytest.param(
            lambda p: dataclasses.replace(p, children=(), fields={"person": p.fields["person"]}),
            id="no membership",
        ),
        pytest.param(
            lambda p: dataclasses.replace(
                p,
                children=(*p.children, "party"),
                fields={**p.fields, "party": {"name": p.fields["person"]["full_name"]}},
            ),
            id="a party already",
        ),
        pytest.param(
            lambda p: dataclasses.replace(p, children=(*(f"c{i}" for i in range(9)), "membership")),
            id="ten children",
        ),
    ],
)
def test_other_proposals_are_left_as_they_are(
    rules: Proposal, entities: dict[str, EntityDef], columns: list[str], change: Any
) -> None:
    proposal = change(rules)
    assert customers(proposal, entities, columns, ZONE) is proposal


def test_nothing_without_a_proposal_or_the_entities(
    rules: Proposal, entities: dict[str, EntityDef], columns: list[str]
) -> None:
    assert customers(None, entities, columns, ZONE) is None
    fewer = {k: v for k, v in entities.items() if k != "party"}
    assert customers(rules, fewer, columns, ZONE) is rules


@pytest.mark.parametrize(
    ("start", "zone", "expected"),
    [
        ('parse_date(col("d"), "%m/%d/%Y")', ZONE, f'parse_datetime(col("d"), "%m/%d/%Y", "{ZONE}")'),
        ('parse_date(col("d"), "%m/%d/%Y")', None, 'parse_datetime(col("d"), "%m/%d/%Y")'),
        ('cast(col("d"), date)', ZONE, f'parse_datetime(col("d"), "%Y-%m-%d", "{ZONE}")'),
        (
            'coalesce(parse_date(col("d"), "%d/%m/%Y"), cast(col("e"), date))',
            None,
            'coalesce(parse_datetime(col("d"), "%d/%m/%Y"), parse_datetime(col("e"), "%Y-%m-%d"))',
        ),
        ('excel_serial_to_date(cast(col("d"), int))', ZONE, None),  # a day number: no text to read
        ('lit("2024-01-01")', ZONE, None),
        ('parse_date(col("missing"), "%Y-%m-%d")', ZONE, None),
        ("not an expression (", ZONE, None),
    ],
)
def test_first_seen(start: str, zone: str | None, expected: str | None) -> None:
    assert first_seen(start, ["d", "e"], zone) == expected


@pytest.mark.parametrize(
    ("start", "value", "zone", "expected"),
    [
        ('cast(col("d"), date)', "2024-08-15", ZONE, datetime(2024, 8, 14, 18, 30, tzinfo=UTC)),
        ('cast(col("d"), date)', "2024-08-15", None, datetime(2024, 8, 15, tzinfo=UTC)),
        ('parse_date(col("d"), "%d/%m/%Y")', "15/08/2024", ZONE, datetime(2024, 8, 14, 18, 30, tzinfo=UTC)),
        ('parse_date(col("d"), "%d/%m/%Y")', "31/02/2024", ZONE, None),
    ],
)
def test_first_seen_is_midnight_of_the_start(
    duck: duckdb.DuckDBPyConnection, start: str, value: str, zone: str | None, expected: datetime | None
) -> None:
    expr = first_seen(start, ["d"], zone)
    assert expr is not None
    compiled = compile_expr(expr, DUCKDB, {"d": DslType.TEXT}, target=DslType.TIMESTAMP)
    n = len(compiled.params) + 1
    row = duck.execute(
        f'SELECT {compiled.sql} FROM (SELECT CAST(${n} AS TEXT) AS "d")', [*compiled.params, value]
    ).fetchone()
    assert row is not None
    got = row[0]
    assert (got if got is None else got.astimezone(UTC)) == expected


def test_a_member_whose_customer_is_in_another_table_is_that_customer(
    rules: Proposal, entities: dict[str, EntityDef], columns: list[str]
) -> None:
    """The source declares it (``links``, ADR-0193): no second party, and the membership is sold to the same one."""
    known = FieldProposal('ref_of(party, "customers", trim(col("customer_id")))', 1.0)
    fields = {**rules.fields, "person": {**rules.fields["person"], "party_id": known}}
    found = customers(dataclasses.replace(rules, fields=fields), entities, columns, ZONE)
    assert found is not None and found.children == ("membership",)
    assert found.fields["membership"] == {**rules.fields["membership"], "party_id": known}
    assert found.fields["person"] == fields["person"]

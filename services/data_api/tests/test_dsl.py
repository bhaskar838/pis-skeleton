"""``POST /v1/dsl/validate`` against a real tenant DB (P2-T13b1, ADR-0071): an expression typed against the dataset's
columns and its field, after an unpivot and with lookups, the problem's position, completions at the cursor, and what
the route refuses."""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from control_api.registry import RegistryActivities
from control_api.testing import seed_dataset

pytestmark = pytest.mark.integration


@pytest.fixture(scope="module")
async def workspace(control: Any, s3_client: Any) -> dict[str, Any]:
    """One organisation: Fees (a member, an amount, a branch code and two month columns) and Branches (a lookup)."""
    token, org = await control.signup("Typing Co", "IN")
    registry = RegistryActivities(
        control.settings, s3_client, control.state.workflows.activities.role_password
    )
    fees = await seed_dataset(
        registry,
        s3_client,
        org,
        {
            "member_id": ["1"],
            "amount": ["1,250.00"],
            "branch": ["B01"],
            "joined": ["01/02/2024"],
            "jan_2025": ["100"],
            "feb_2025": ["120"],
        },
        name="Fees",
    )
    branches = await seed_dataset(
        registry, s3_client, org, {"Code": ["B01"], "Name": ["Andheri"]}, name="Branches"
    )
    return {"token": token, "org": org, "fees": fees.dataset_id, "branches": branches.dataset_id}


async def validate(control: Any, data: Any, ws: dict[str, Any], **body: Any) -> Any:
    return await data.client.post(
        "/v1/dsl/validate",
        json={"dataset_id": ws["fees"]} | body,
        headers=control.auth(ws["token"], ws["org"]["id"]),
    )


async def test_an_expression_that_fits_its_field(control: Any, data: Any, workspace: dict[str, Any]) -> None:
    r = await validate(
        control,
        data,
        workspace,
        expr='to_minor(parse_amount(col("amount"), "en_IN"), "INR")',
        entity="membership",
        field="fee_minor",
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body == {
        "valid": True,
        "type": "int",
        "expected": "int",
        "weight": body["weight"],
        "max_weight": 10_000,
        "problem": None,
        "completions": None,
    }
    assert 0 < body["weight"] <= 10_000
    alone = (await validate(control, data, workspace, expr='trim(col("member_id"))')).json()
    assert (alone["valid"], alone["type"], alone["expected"]) == (True, "text", None)
    key = (await validate(control, data, workspace, expr='col("member_id")', field="source_pk")).json()
    assert (key["valid"], key["expected"]) == (True, "text")
    attribute = await validate(control, data, workspace, expr='col("branch")', field="attributes.branch_code")
    assert attribute.json()["valid"] is True


async def test_problems_carry_their_position(control: Any, data: Any, workspace: dict[str, Any]) -> None:
    wrong_type = (
        await validate(
            control,
            data,
            workspace,
            expr='parse_amount(col("amount"), "en_IN")',
            entity="membership",
            field="fee_minor",
        )
    ).json()
    assert wrong_type["valid"] is False and wrong_type["expected"] == "int"
    assert wrong_type["problem"] == {
        "message": "the expression gives decimal, the field needs int",
        "line": 1,
        "column": 1,
    }
    unknown = (await validate(control, data, workspace, expr='col("nope")')).json()
    assert unknown["problem"] == {"message": "no column 'nope' in this dataset", "line": 1, "column": 5}
    unfinished = (await validate(control, data, workspace, expr='trim(col("member_id"')).json()
    assert (unfinished["valid"], unfinished["problem"]["column"]) == (False, 21)
    empty = (await validate(control, data, workspace, expr="")).json()
    assert empty["valid"] is False and empty["problem"] is not None


async def test_unpivot_and_lookups(control: Any, data: Any, workspace: dict[str, Any]) -> None:
    unpivot = {"columns": ["jan_2025", "feb_2025"], "name": "month", "value": "amount_due"}
    turned = (
        await validate(
            control, data, workspace, expr='concat(col("month"), col("amount_due"))', unpivot=unpivot
        )
    ).json()
    assert turned["valid"] is True, turned
    gone = (await validate(control, data, workspace, expr='col("jan_2025")', unpivot=unpivot)).json()
    assert gone["problem"]["message"] == "no column 'jan_2025' in this dataset"
    expr = 'lookup(branches, "Code", col("branch"), "Name")'
    found = (
        await validate(control, data, workspace, expr=expr, lookups={"branches": workspace["branches"]})
    ).json()
    assert (found["valid"], found["type"]) == (True, "text")
    undeclared = (await validate(control, data, workspace, expr=expr)).json()
    assert undeclared["valid"] is False
    wrong = 'lookup(branches, "Region", col("branch"), "Name")'
    missing = (
        await validate(control, data, workspace, expr=wrong, lookups={"branches": workspace["branches"]})
    ).json()
    assert missing["valid"] is False and "Region" in missing["problem"]["message"]


async def test_refs_fit_only_their_entity(control: Any, data: Any, workspace: dict[str, Any]) -> None:
    fits = (
        await validate(control, data, workspace, expr="ref(person)", entity="membership", field="person_id")
    ).json()
    assert (fits["valid"], fits["type"], fits["expected"]) == (True, "uuid", "uuid")
    other = (
        await validate(control, data, workspace, expr="ref(location)", entity="membership", field="person_id")
    ).json()
    assert other["valid"] is False and other["problem"]["message"] == "ref(location) does not fit this field"
    not_ref = (
        await validate(control, data, workspace, expr="ref(person)", entity="membership", field="plan_name")
    ).json()
    assert not_ref["valid"] is False


async def test_a_reference_to_another_tables_record(
    control: Any, data: Any, workspace: dict[str, Any]
) -> None:
    """ADR-0193: typed like any field, its key over this dataset's columns; whether that table's mapping makes such a
    record is the dry run's to say."""

    async def said(expr: str) -> dict[str, Any]:
        found: dict[str, Any] = (
            await validate(control, data, workspace, expr=expr, entity="membership", field="person_id")
        ).json()
        return found

    fits = await said('ref_of(person, "people", trim(col("member_id")))')
    assert (fits["valid"], fits["type"], fits["expected"], fits["problem"]) == (True, "uuid", "uuid", None)
    for expr, message in (
        ('ref_of(location, "people", col("member_id"))', "ref_of(location, ...) does not fit this field"),
        ('ref_of(person, "people", col("nobody"))', "nobody"),
        ('ref_of(person, "people", cast(col("member_id"), int))', "the field needs text"),
        ("ref_of(person, people)", 'write ref_of(entity, "stream", key)'),
    ):
        wrong = await said(expr)
        assert wrong["valid"] is False and message in wrong["problem"]["message"], expr


async def test_completions_at_the_cursor(control: Any, data: Any, workspace: dict[str, Any]) -> None:
    expr = 'trim(col("me'
    r = (await validate(control, data, workspace, expr=expr, at=len(expr))).json()
    assert r["valid"] is False
    assert r["completions"]["start"] == len('trim(col("')
    assert [(c["label"], c["kind"]) for c in r["completions"]["items"]] == [("member_id", "column")]
    expr = "pa"
    functions = (await validate(control, data, workspace, expr=expr, at=2)).json()["completions"]
    assert functions["start"] == 0
    assert [c["label"] for c in functions["items"]] == ["parse_amount", "parse_date", "parse_datetime"]
    assert functions["items"][0]["insert"] == "parse_amount("
    expr = 'lookup(branches, "'
    lookup = (
        await validate(
            control, data, workspace, expr=expr, at=len(expr), lookups={"branches": workspace["branches"]}
        )
    ).json()["completions"]
    assert [c["label"] for c in lookup["items"]] == ["Code", "Name"]
    expr = 'parse_amount(col("amount"), "en_'
    locales = (await validate(control, data, workspace, expr=expr, at=len(expr))).json()["completions"]
    assert locales["items"] and all(c["kind"] == "locale" for c in locales["items"])
    assert "en_IN" in {c["label"] for c in locales["items"]}


async def test_what_the_route_refuses(control: Any, data: Any, workspace: dict[str, Any]) -> None:
    unknown = await validate(control, data, workspace, dataset_id=str(uuid.uuid4()), expr='col("a")')
    assert unknown.status_code == 404
    lookup = await validate(
        control, data, workspace, expr='col("a")', lookups={"elsewhere": str(uuid.uuid4())}
    )
    assert lookup.status_code == 422 and lookup.json()["type"].endswith("dsl-lookup")
    alias = await validate(
        control, data, workspace, expr='col("a")', lookups={"Bad-Name": workspace["branches"]}
    )
    assert alias.status_code == 422 and alias.json()["type"].endswith("dsl-lookup")
    for entity, field in ((None, "full_name"), ("starship", "name"), ("person", "warp_factor")):
        r = await validate(control, data, workspace, expr='col("member_id")', entity=entity, field=field)
        assert r.status_code == 422 and r.json()["type"].endswith("dsl-field"), (entity, field, r.text)
    long = await validate(control, data, workspace, expr="x" * 4001)
    assert long.status_code == 422

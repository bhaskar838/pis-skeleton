"""The compiler (ADR-0046): stage rows from Bronze-shaped Parquet in DuckDB, quarantine codes, and specs it refuses."""

from __future__ import annotations

import datetime as dt
import json
from decimal import Decimal
from typing import Any

import pytest

from dcs_transform.compiler import COMPILER_VERSION, TransformError
from dcs_transform.ids import core_id


def by_pk(rows: list[dict[str, Any]]) -> dict[Any, list[dict[str, Any]]]:
    out: dict[Any, list[dict[str, Any]]] = {}
    for r in rows:
        out.setdefault(r["source_pk"], []).append(r)
    return out


def test_members_stage_rows(
    members: Any, members_spec: dict[str, Any], bronze: Any, compile_for: Any, run: Any
) -> None:
    compiled = compile_for(members_spec)
    person, membership = compiled.entities
    assert (person.table, membership.table) == ("person", "membership")
    assert [f.name for f in person.fields] == ["full_name", "phone_e164", "date_of_birth"]
    # The explicit attribute, then every column no expression reads, under its own name.
    assert person.attribute_keys == ("branch_code", "Remarks")
    assert membership.attribute_keys == ()

    workdir, files = bronze(members.columns, members.rows)
    rows = by_pk(run(person, workdir, files))
    assert set(rows) == {"M1", "M2", None, "M4"}  # the subtotal row (Hidden = yes) is filtered out
    first, last = rows["M1"]
    pid = core_id(members.tenant, "person", members.source, members.stream, "M1")
    assert first["id"] == last["id"] == pid
    assert first["reasons"] == ["duplicate_key"] and last["reasons"] == []  # the last row wins
    assert last["v_full_name"] == "Asha R" and last["v_phone_e164"] == "+919812345678"
    assert last["v_date_of_birth"] == dt.date(1990, 8, 5)
    assert last["attr_values"] == ["North", None] and last["shown"] is None
    assert (last["row_no"], json.loads(last["locator"])) == (3, {"row": 4})

    (m2,) = rows["M2"]
    assert m2["reasons"] == ["unreadable:date_of_birth"]  # 31/02 does not exist
    assert m2["shown"] == ["Ravi Kumar", "N/A", "31/02/1991"]  # the phone N/A is just empty: a text field
    assert m2["v_phone_e164"] is None
    (no_key,) = rows[None]
    assert no_key["id"] is None and no_key["reasons"] == ["missing_key"]
    assert no_key["shown"] == ["No Key", None, None]
    (m4,) = rows["M4"]
    assert m4["reasons"] == ["unreadable:date_of_birth"]  # month 13
    assert m4["v_phone_e164"] == "+442079460958"  # written with +44: its own country, whatever the region

    children = by_pk(run(membership, workdir, files))
    assert set(children) == {
        "M1",
        None,
        "M4",
    }  # M2 has no plan and no fee: no membership, despite the constant INR
    c_first, c_last = children["M1"]
    assert c_last["id"] == core_id(members.tenant, "membership", members.source, members.stream, "M1")
    assert c_last["v_person_id"] == pid and c_first["v_person_id"] == pid
    assert (c_last["v_plan_name"], c_last["v_currency"], c_last["v_fee_minor"]) == ("Silver", "INR", 100000)
    assert c_first["reasons"] == ["duplicate_key"]
    assert children["M4"][0]["reasons"] == ["unreadable:fee_minor"]
    assert children["M4"][0]["shown"] == [
        str(core_id(members.tenant, "person", members.source, members.stream, "M4")),
        "Gold",
        "INR",
        "abc",
    ]


def test_values_reach_their_fields_only_when_they_fit(bronze: Any, compile_for: Any, run: Any) -> None:
    spec = {
        "mapping_spec_version": "1.0",
        "dataset_id": "0b9e6c1a-4f2d-4c1e-9a7b-3d5e8f1a2b3c",
        "target_entity": "address",
        "version": 2,
        "status": "ACCEPTED",
        "source_pk": 'col("Id")',
        "fields": {
            "kind": {"expr": 'lower(col("Kind"))'},
            "country_code": {"expr": 'upper(col("Country"))'},
            "latitude": {"expr": 'cast(col("Lat"), decimal)'},
            "is_primary": {"expr": 'cast(col("Primary"), bool)'},
            "src_created_at": {"expr": "null"},
            "is_deleted": {"expr": 'cast(col("Deleted"), bool)'},
        },
        "provenance": {"proposer": "user:u1", "reviewed_by": "u1", "reviewed_at": "2026-12-08T10:00:00Z"},
    }
    columns = ["Id", "Kind", "Country", "Lat", "Primary", "Deleted", '"quoted" col']
    rows = [
        ("A1", "Billing", "in", "12.971599", "yes", "no", "x"),
        ("A2", "home office", "IND", "1234.5", "maybe", None, None),
        ("A3", None, "zz", "-12.5", None, "1", None),
    ]
    workdir, files = bronze(columns, rows)
    (plan,) = compile_for(spec, columns).entities
    assert plan.attribute_keys == ('"quoted" col',)
    out = {r["source_pk"]: r for r in run(plan, workdir, files)}
    a1, a2, a3 = out["A1"], out["A2"], out["A3"]
    assert a1["reasons"] == [] and a1["v_latitude"] == Decimal("12.971599") and a1["v_is_primary"] is True
    assert a1["v_is_deleted"] is False and a1["attr_values"] == ["x"] and a1["v_src_created_at"] is None
    assert a2["reasons"] == [
        "not_allowed:kind",
        "not_allowed:country_code",
        "out_of_range:latitude",
        "unreadable:is_primary",
    ]
    assert (
        a3["reasons"] == [] and a3["v_country_code"] == "ZZ" and a3["v_is_deleted"] is True
    )  # ZZ is a valid shape


def test_required_fields(bronze: Any, compile_for: Any, run: Any) -> None:
    spec = {
        "mapping_spec_version": "1.0",
        "dataset_id": "0b9e6c1a-4f2d-4c1e-9a7b-3d5e8f1a2b3c",
        "target_entity": "location",
        "version": 1,
        "status": "AUTO_ACCEPTED",
        "source_pk": 'hash_id(col("Branch"), col("City"))',
        "fields": {
            "name": {"expr": 'trim(col("Branch"))'},
            "opened_on": {"expr": 'parse_date(col("Opened"), "%Y-%m-%d")'},
        },
        "provenance": {"proposer": "rules:v1"},
    }
    columns = ["Branch", "City", "Opened"]
    workdir, files = bronze(
        columns, [("North", "Pune", "2020-01-31"), ("  ", "Pune", "2021-02-30"), ("South", None, None)]
    )
    (plan,) = compile_for(spec, columns).entities
    rows = run(plan, workdir, files)
    assert [r["reasons"] for r in rows] == [[], ["required:name", "unreadable:opened_on"], []]
    assert len(rows[0]["source_pk"]) == 64  # hash_id: SHA-256 in hex


def test_a_child_that_reads_nothing_has_a_row_for_every_source_row(
    bronze: Any, compile_for: Any, run: Any
) -> None:
    spec = {
        "mapping_spec_version": "1.0",
        "dataset_id": "0b9e6c1a-4f2d-4c1e-9a7b-3d5e8f1a2b3c",
        "target_entity": "party",
        "also_creates": ["person"],
        "version": 1,
        "status": "AUTO_ACCEPTED",
        "source_pk": 'col("Code")',
        "fields": {"attributes.note": {"expr": 'col("Note")'}},
        "child_mappings": {"person": {"fields": {"party_id": {"expr": "ref(party)"}}}},
        "provenance": {"proposer": "rules:v1"},
    }
    workdir, files = bronze(["Code", "Note"], [("P1", None), ("P2", "hi")])
    party, person = compile_for(spec, ["Code", "Note"]).entities
    assert party.fields == () and party.attribute_keys == ("note",)
    parties = run(party, workdir, files)
    assert [r["attr_values"] for r in parties] == [[None], ["hi"]]
    people = run(person, workdir, files)
    assert [r["v_party_id"] for r in people] == [r["id"] for r in parties]


def test_reserved_columns_are_not_data(
    bronze: Any, compile_for: Any, members: Any, members_spec: dict[str, Any]
) -> None:
    columns = [*members.columns, "__dcs_row_number", "__dcs_source_locator"]
    person = compile_for(members_spec, columns).entities[0]
    assert person.attribute_keys == ("branch_code", "Remarks")
    members_spec["fields"]["full_name"]["expr"] = 'col("__dcs_row_number")'
    with pytest.raises(TransformError, match="column"):
        compile_for(members_spec, columns)


def test_the_compiled_document(compile_for: Any, members_spec: dict[str, Any]) -> None:
    doc = compile_for(members_spec).document()
    assert doc["compiler"] == COMPILER_VERSION
    assert [e["entity"] for e in doc["entities"]] == ["person", "membership"]
    assert json.loads(json.dumps(doc)) == doc
    assert doc["entities"][0]["params"][-3:] == ["org_test", "src_files", "t001_members"]


@pytest.mark.parametrize(
    ("path", "value", "problem"),
    [
        (("status",), "DRAFT", "/status: only an accepted spec loads, this one is DRAFT"),
        (("fields", "nickname"), {"expr": 'col("Name")'}, "/fields/nickname: person has no field nickname"),
        (
            ("fields", "full_name", "expr"),
            'trim(col("Nmae"))',
            "/fields/full_name: no column 'Nmae' in this dataset",
        ),
        (("fields", "full_name", "expr"), "trim(", "/fields/full_name:"),
        (
            ("fields", "date_of_birth", "expr"),
            'trim(col("DOB"))',
            "/fields/date_of_birth: the expression gives text",
        ),
        (("source_pk",), 'parse_date(col("DOB"), "%d/%m/%Y")', "/source_pk: the expression gives date"),
        (("row_filters", 0, "exclude"), 'col("Hidden")', "/row_filters/0/exclude: the expression gives text"),
        (("row_filters", 0, "exclude"), "cast(", "/row_filters/0/exclude:"),
        (
            ("child_mappings", "membership", "fields", "person_id", "expr"),
            "ref(party)",
            "ref(party) does not fit",
        ),
        (
            ("child_mappings", "membership", "fields", "party_id"),
            {"expr": "ref(party)"},
            "this spec creates no party",
        ),
        (
            ("child_mappings", "membership", "fields", "plan_name", "expr"),
            "ref(person)",
            "ref(person) does not fit",
        ),
    ],
)
def test_specs_that_do_not_compile(
    compile_for: Any, members_spec: dict[str, Any], path: tuple[Any, ...], value: Any, problem: str
) -> None:
    node: Any = members_spec
    for part in path[:-1]:
        node = node[part]
    node[path[-1]] = value
    with pytest.raises(TransformError) as caught:
        compile_for(members_spec)
    assert any(problem in p for p in caught.value.problems), caught.value.problems
    assert len(caught.value.problems) == len(set(caught.value.problems))


def test_secret_fields_and_unknown_entities_are_refused(
    compile_for: Any, members_spec: dict[str, Any]
) -> None:
    spec = {
        "mapping_spec_version": "1.0",
        "dataset_id": "0b9e6c1a-4f2d-4c1e-9a7b-3d5e8f1a2b3c",
        "target_entity": "identifier",
        "version": 1,
        "status": "AUTO_ACCEPTED",
        "source_pk": 'col("Member ID")',
        "fields": {"scheme": {"expr": '"pan"'}, "secret_value": {"expr": 'col("Name")'}},
        "provenance": {"proposer": "rules:v1"},
    }
    with pytest.raises(TransformError, match="secret fields are not loaded yet"):
        compile_for(spec)
    from dcs_cbm.entities import CBM
    from dcs_transform.compiler import compile_spec
    from dcs_transform.loader import field_dictionary

    with pytest.raises(TransformError, match="membership: not an entity of this CBM version"):
        compile_spec(
            members_spec,
            columns=["Member ID"],
            entities={"person": CBM.entity("person")},
            dictionary=field_dictionary(),
            tenant_id="t",
            source_id="s",
            stream="x",
        )


@pytest.mark.parametrize(
    ("entity", "fields", "problem"),
    [
        (
            "order",
            {
                "number": {"expr": 'col("Member ID")'},
                "ordered_at": {"expr": 'parse_date(col("DOB"), "%d/%m/%Y")'},
            },
            "order: fact entities load from P2-T2b",
        ),
        (
            "employee",
            {"full_name": {"expr": 'col("Name")'}},
            "employee: loads once employee names and IDs are pseudonymised (P2-T9c, §8.6)",
        ),
    ],
)
def test_facts_and_employees_are_refused(
    compile_for: Any, entity: str, fields: dict[str, Any], problem: str
) -> None:
    spec = {
        "mapping_spec_version": "1.0",
        "dataset_id": "0b9e6c1a-4f2d-4c1e-9a7b-3d5e8f1a2b3c",
        "target_entity": entity,
        "version": 1,
        "status": "AUTO_ACCEPTED",
        "source_pk": 'col("Member ID")',
        "fields": fields,
        "provenance": {"proposer": "rules:v1"},
    }
    with pytest.raises(TransformError) as caught:
        compile_for(spec)
    assert problem in caught.value.problems

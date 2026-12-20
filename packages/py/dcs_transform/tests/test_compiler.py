"""The compiler (ADR-0046): stage rows from Bronze-shaped Parquet in DuckDB, quarantine codes, and specs it refuses."""

from __future__ import annotations

import datetime as dt
import json
from decimal import Decimal
from typing import Any

import pytest

from dcs_transform.compiler import COMPILER_VERSION, Protect, TransformError, absent_columns
from dcs_transform.ids import core_id, keyed_pk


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


def test_a_carried_version_reads_the_columns_its_batch_lacks_as_null(
    members: Any, members_spec: dict[str, Any], bronze: Any, compile_for: Any, run: Any
) -> None:
    """A stream's later batch keeps its mapping (ADR-0120), and an API batch's Bronze has only the fields its
    records hold: compiled ``sparse``, what it lacks reads as null."""
    columns = [c for c in members.columns if c not in ("DOB", "Fee", "Remarks")]
    rows = [tuple(v for c, v in zip(members.columns, r, strict=True) if c in columns) for r in members.rows]
    with pytest.raises(TransformError, match="DOB"):
        compile_for(members_spec, columns)
    assert absent_columns(members_spec, columns) == ["DOB", "Fee"]
    assert absent_columns({**members_spec, "source_pk": "trim("}, columns) == ["DOB", "Fee"]
    person, membership = compile_for(members_spec, columns, sparse=True).entities
    assert person.attribute_keys == ("branch_code",)  # nothing absent is kept as an attribute
    workdir, files = bronze(columns, rows)
    (m2,) = by_pk(run(person, workdir, files))["M2"]
    assert (m2["reasons"], m2["v_date_of_birth"], m2["v_full_name"]) == ([], None, "Ravi Kumar")
    last = by_pk(run(membership, workdir, files))["M1"][1]
    assert (last["v_plan_name"], last["v_fee_minor"], last["reasons"]) == ("Silver", None, [])
    assert compile_for(members_spec, sparse=True) == compile_for(members_spec)  # nothing absent: the same
    # An unpivot's name and value are made from its columns, never read from the Bronze: they are not absent.
    wide = {**members_spec, "unpivot": {"columns": ["Fee"], "name": "Month", "value": "DOB"}}
    assert absent_columns(wide, columns) == ["Fee"]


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


SECRETS: dict[str, Any] = {
    "mapping_spec_version": "1.0",
    "dataset_id": "0b9e6c1a-4f2d-4c1e-9a7b-3d5e8f1a2b3c",
    "target_entity": "identifier",
    "version": 1,
    "status": "AUTO_ACCEPTED",
    "source_pk": 'col("Member ID")',
    "fields": {"scheme": {"expr": '"pan"'}, "secret_value": {"expr": 'col("Mobile No")'}},
    "provenance": {"proposer": "rules:v1"},
}
EMPLOYEES: dict[str, Any] = {
    "mapping_spec_version": "1.0",
    "dataset_id": "0b9e6c1a-4f2d-4c1e-9a7b-3d5e8f1a2b3c",
    "target_entity": "employee",
    "also_creates": ["employment_event"],
    "version": 1,
    "status": "AUTO_ACCEPTED",
    "source_pk": 'trim(col("Member ID"))',
    "row_filters": [{"exclude": 'cast(col("Hidden"), bool)'}],
    "fields": {
        "employee_code": {"expr": 'trim(col("Member ID"))'},
        "full_name": {"expr": 'title(trim(col("Name")))'},
        "phone_e164": {"expr": 'phone_e164(col("Mobile No"), "IN")'},
        "hired_on": {"expr": 'parse_date(col("DOB"), "%d/%m/%Y")'},
        "attributes.branch": {"expr": 'col("Branch")'},
    },
    "child_mappings": {
        "employment_event": {
            "fields": {
                "employee_id": {"expr": "ref(employee)"},
                "event_type": {"expr": '"hired"'},
                "occurred_on": {"expr": 'parse_date(col("DOB"), "%d/%m/%Y")'},
            }
        }
    },
    "provenance": {"proposer": "rules:v1"},
}


def test_a_secret_field_is_staged_for_the_loader_to_protect(
    members: Any, bronze: Any, compile_for: Any, run: Any, keys: Any
) -> None:
    (plan,) = compile_for(SECRETS).entities
    secret = {f.name: f for f in plan.fields}["secret_value"]
    assert secret.protect is Protect.SECRET and {f.name: f.protect for f in plan.fields}["scheme"] is None
    # The loader fills the core columns from the value as staged (ADR-0069)
    assert [c for c, _ in secret.columns] == [
        "v_secret_value_enc",
        "v_secret_value_hmac",
        "v_secret_value_hint",
    ]
    assert plan.protected and not (plan.keyed or plan.protect_key or plan.protect_attributes)
    workdir, files = bronze(members.columns, members.rows)
    rows = {r["source_pk"]: r for r in run(plan, workdir, files)}
    assert rows["M1"]["v_secret_value"] == "98123 45678"  # still in DuckDB, in this process
    assert rows["M1"]["id"] == core_id(members.tenant, "identifier", members.source, members.stream, "M1")
    assert rows[None]["reasons"] == ["missing_key"] and rows[None]["shown"] == ["pan", None]  # never shown


def test_a_secret_columns_value_goes_nowhere_else_in_clear(
    members: Any, bronze: Any, compile_for: Any, run: Any, keys: Any
) -> None:
    copied = SECRETS | {
        "fields": SECRETS["fields"]
        | {"value": {"expr": 'trim(col("Mobile No"))'}, "attributes.note": {"expr": 'col("Mobile No")'}}
    }
    with pytest.raises(TransformError) as caught:
        compile_for(copied)
    assert caught.value.problems == [
        "/fields/value: reads 'Mobile No', which a secret field reads: it would be stored in clear",
        "/fields/attributes.note: reads 'Mobile No', which a secret field reads: it would be stored in clear",
    ]
    # A key that reads it is protected instead: a pseudonym, and IDs from a keyed key
    (plan,) = compile_for(SECRETS | {"source_pk": 'col("Mobile No")'}).entities
    assert plan.keyed and plan.protect_key and not plan.protect_attributes
    workdir, files = bronze(members.columns, members.rows)
    with pytest.raises(TransformError, match="its IDs are keyed"):
        run(plan, workdir, files)
    rows = run(plan, workdir, files, keys=keys)
    keyed = keyed_pk(keys.identity, "98123 45678")
    assert rows[0]["id"] == core_id(members.tenant, "identifier", members.source, members.stream, keyed)


def test_employees_are_pseudonymous(members: Any, bronze: Any, compile_for: Any, run: Any, keys: Any) -> None:
    compiled = compile_for(EMPLOYEES)
    employee, event = compiled.entities
    assert {f.name: f.protect for f in employee.fields} == {
        "employee_code": Protect.PSEUDONYM,
        "full_name": Protect.PSEUDONYM,
        "phone_e164": Protect.PSEUDONYM,
        "hired_on": None,
    }
    # Every column no expression reads is still kept, as a pseudonym like every attribute value
    assert employee.attribute_keys == ("branch", "Plan", "Fee", "Remarks")
    assert employee.keyed and employee.protect_key and employee.protect_attributes
    # The child shares the source key, so its key and ID are protected too; its own fields are not personal
    assert event.keyed and event.protect_key and not event.protect_attributes
    assert all(f.protect is None for f in event.fields)

    workdir, files = bronze(members.columns, members.rows)
    rows = {r["source_pk"]: r for r in run(employee, workdir, files, keys=keys)}
    eid = core_id(members.tenant, "employee", members.source, members.stream, keyed_pk(keys.identity, "M2"))
    assert rows["M2"]["id"] == eid and eid != core_id(
        members.tenant, "employee", members.source, members.stream, "M2"
    )
    assert (
        rows["M2"]["reasons"] == ["unreadable:hired_on"] and rows["M2"]["shown"] == [None] * 4
    )  # nothing shown
    events = {r["source_pk"]: r for r in run(event, workdir, files, keys=keys)}
    assert events["M1"]["v_employee_id"] == rows["M1"]["id"]
    assert keys.identity.hex() not in json.dumps(compiled.document())  # the key is an argument, never kept


def test_unknown_entities_are_refused(compile_for: Any, members_spec: dict[str, Any]) -> None:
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


def test_facts_compile(compile_for: Any) -> None:
    spec = {
        "mapping_spec_version": "1.0",
        "dataset_id": "0b9e6c1a-4f2d-4c1e-9a7b-3d5e8f1a2b3c",
        "version": 1,
        "status": "AUTO_ACCEPTED",
        "source_pk": 'col("Member ID")',
        "provenance": {"proposer": "rules:v1"},
    }
    invoice = spec | {
        "target_entity": "invoice",
        "fields": {
            "number": {"expr": 'col("Member ID")'},
            "issued_on": {"expr": 'parse_date(col("DOB"), "%d/%m/%Y")'},
        },
    }
    (plan,) = compile_for(invoice).entities
    assert plan.table == "invoice" and [f.name for f in plan.fields] == ["number", "issued_on"]

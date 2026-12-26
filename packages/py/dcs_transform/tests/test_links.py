"""References to the records another stream of the same source makes (ADR-0193): ``ref_of(entity, "stream", key)``."""

from __future__ import annotations

import copy
import json
from typing import Any

import pytest

from dcs_cbm.entities import CBM
from dcs_transform.compiler import CompiledSpec, ParentSpec, TransformError, compile_spec
from dcs_transform.ids import core_id, keyed_pk
from dcs_transform.links import holds, linked_streams, parent_spec
from dcs_transform.loader import field_dictionary

TENANT, SOURCE = "org_shop", "src_shop"
ENTITIES = {e.table: e for e in CBM.entities}
ID = 'trim(col("id"))'
COLUMNS = ("id", "order_id", "product_id", "qty")
LINE: dict[str, Any] = {
    "mapping_spec_version": "3.0",
    "dataset_id": "0b9e6c1a-4f2d-4c1e-9a7b-3d5e8f1a2b3c",
    "target_entity": "order_line",
    "version": 1,
    "status": "AUTO_ACCEPTED",
    "source_pk": ID,
    "fields": {
        "order_id": {"expr": 'ref_of(order, "orders", trim(col("order_id")))'},
        "product_id": {"expr": 'ref_of(product, "products", trim(col("product_id")))'},
        "quantity": {"expr": 'cast(col("qty"), decimal)'},
    },
    "provenance": {"proposer": "rules:v1"},
}
ORDERS = ParentSpec(frozenset({"order", "party"}), 'trim(col("0"))', False)


def spec(target: str = "order_line", **fields: str) -> dict[str, Any]:
    doc = copy.deepcopy(LINE)
    if fields:
        doc["target_entity"] = target
        doc["fields"] = {k: {"expr": v} for k, v in fields.items()}
    return doc


def compiled(
    doc: dict[str, Any],
    columns: tuple[str, ...] = COLUMNS,
    parents: dict[str, ParentSpec] | None = None,
    *,
    stream: str = "order_items",
    trial: bool = False,
) -> CompiledSpec:
    return compile_spec(
        doc,
        columns=columns,
        entities=ENTITIES,
        dictionary=field_dictionary(),
        tenant_id=TENANT,
        source_id=SOURCE,
        stream=stream,
        trial=trial,
        parents=parents,
    )


def record(entity: str, stream: str, key: str) -> Any:
    return core_id(TENANT, entity, SOURCE, stream, key)


def test_a_stored_spec_says_whether_its_references_still_hold() -> None:
    assert holds(LINE, "orders", ORDERS) == (True,)
    assert holds(LINE, "orders", None) == (True,)  # not mapped yet: taken at the reference's word
    # the orders are now mapped as something else, or keyed by another shape of value
    assert holds(LINE, "orders", ParentSpec(frozenset({"invoice"}), ORDERS.key, False)) == (False,)
    assert holds(LINE, "orders", ParentSpec(ORDERS.entities, 'cast(col("0"), int)', False)) == (False,)
    assert holds(LINE, "elsewhere", ORDERS) == ()
    twice = spec(
        "payment",
        order_id='ref_of(order, "orders", trim(col("order_id")))',
        party_id='ref_of(party, "orders", trim(col("order_id")))',
    )
    assert holds(twice, "orders", ParentSpec(frozenset({"order"}), ORDERS.key, False)) == (True, False)
    # what cannot be read says nothing about a link
    assert (
        holds(spec("payment", order_id='ref_of(order, "orders"', number='trim(col("id"))'), "orders", None)
        == ()
    )


def test_a_line_refers_to_its_orders_record(bronze: Any, run: Any) -> None:
    rows = [("1", " 5001 ", "7", "2"), ("2", "5001", None, "1"), ("3", None, "7", "4")]
    workdir, files = bronze(COLUMNS, rows)
    # the parent is known or not: the ID is the same
    for parents in (None, {"orders": ORDERS}):
        made = compiled(LINE, parents=parents)
        (plan,) = made.entities
        assert made.broken == () and not plan.keyed
        # its columns stay with the line: the ID cannot be read back
        assert plan.attribute_keys == ("order_id", "product_id")
        one, two, three = run(plan, workdir, files)
        assert one["v_order_id"] == two["v_order_id"] == record("order", "orders", "5001")
        assert one["v_product_id"] == record("product", "products", "7") and two["v_product_id"] is None
        assert one["reasons"] == two["reasons"] == [] and one["attr_values"] == [" 5001 ", "7"]
        assert three["reasons"] == ["required:order_id"] and three["v_order_id"] is None
        assert three["shown"][1] == str(record("product", "products", "7"))


def test_a_key_of_several_columns_is_whole_or_names_nothing(bronze: Any, run: Any) -> None:
    columns = ("company", "no", "line")
    doc = spec(
        order_id='ref_of(order, "orders", hash_id(col("company"), col("no")))',
        quantity='cast(col("line"), decimal)',
    ) | {"source_pk": 'hash_id(col("company"), col("no"), col("line"))'}
    parent = spec("order", ordered_at='parse_datetime(col("at"), "%Y-%m-%d %H:%M:%S", "UTC")') | {
        "source_pk": 'hash_id(col("co"), col("number"))'
    }
    made = compiled(doc, columns, {"orders": parent_spec(parent)})  # type: ignore[dict-item]
    workdir, files = bronze(columns, [("A", "1", "1"), ("A", None, "1")])
    whole, part = run(made.entities[0], workdir, files)
    parent_columns = ("co", "number", "at")
    other, parts = bronze(parent_columns, [("A", "1", "2026-12-01 10:00:00")])
    (order,) = run(compiled(parent, parent_columns, stream="orders").entities[0], other, parts)
    assert whole["v_order_id"] == order["id"]
    assert part["v_order_id"] is None and part["reasons"] == ["required:order_id"]


def test_a_reference_alone_makes_no_child_row(bronze: Any, run: Any) -> None:
    doc = spec("person", full_name='col("name")') | {
        "also_creates": ["membership", "party_person_role"],
        "child_mappings": {
            "membership": {
                "fields": {
                    "person_id": {"expr": "ref(person)"},
                    "location_id": {"expr": 'ref_of(location, "branches", trim(col("branch")))'},
                    "plan_name": {"expr": 'col("plan")'},
                }
            },
            "party_person_role": {
                "fields": {
                    "person_id": {"expr": "ref(person)"},
                    "party_id": {"expr": 'ref_of(party, "companies", trim(col("company")))'},
                }
            },
        },
    }
    columns = ("id", "name", "branch", "plan", "company")
    workdir, files = bronze(
        columns,
        [("1", "Asha", "N", "Gold", "9"), ("2", "Ravi", "N", None, None), ("3", "Mo", None, "Gold", "9")],
    )
    _, membership, role = compiled(doc, columns).entities
    memberships = {r["source_pk"]: r for r in run(membership, workdir, files)}
    assert set(memberships) == {"1", "3"}  # Ravi has a branch and no plan
    assert memberships["1"]["v_location_id"] == record("location", "branches", "N")
    assert memberships["3"]["v_location_id"] is None and memberships["3"]["reasons"] == []
    # a child that is nothing but the link has a row for each one there is
    roles = {r["source_pk"]: r for r in run(role, workdir, files)}
    assert set(roles) == {"1", "3"} and all(r["reasons"] == [] for r in roles.values())
    assert roles["1"]["v_party_id"] == record("party", "companies", "9")
    assert roles["1"]["v_person_id"] == record("person", "order_items", "1")


def test_a_row_refers_to_another_of_its_own_stream(bronze: Any, run: Any) -> None:
    columns = ("id", "name", "parent")
    doc = spec(
        "location", name='col("name")', parent_location_id='ref_of(location, "shops", trim(col("parent")))'
    )
    workdir, files = bronze(columns, [("1", "India", None), ("2", "Pune", "1")])
    india, pune = run(compiled(doc, columns, stream="shops").entities[0], workdir, files)
    assert pune["v_parent_location_id"] == india["id"] and india["v_parent_location_id"] is None
    # its own document is the mapping that must make the record, whatever a live version of the stream says
    other = {"shops": ParentSpec(frozenset({"party"}), "x", False)}
    assert compiled(doc, columns, other, stream="shops").broken == ()
    bad = copy.deepcopy(doc) | {"source_pk": 'col("id")'}
    with pytest.raises(
        TransformError, match="the mapping of shops makes no location with a key like this one"
    ):
        compiled(bad, columns, stream="shops")


def test_an_employee_is_referred_to_by_its_keyed_id_and_never_shown(bronze: Any, run: Any, keys: Any) -> None:
    columns = ("id", "subject", "agent", "status", "opened")
    doc = spec(
        "ticket",
        subject='col("subject")',
        status='col("status")',
        opened_at='parse_datetime(col("opened"), "%Y-%m-%d %H:%M:%S", "UTC")',
        assignee_employee_id='ref_of(employee, "staff", trim(col("agent")))',
    )
    made = compiled(doc, columns, {"staff": ParentSpec(frozenset({"employee"}), 'trim(col("0"))', True)})
    (plan,) = made.entities
    assert plan.keyed and plan.protected and not plan.protect_key and not plan.protect_attributes
    assert "agent" not in plan.attribute_keys  # an employee's code would lie there in clear
    workdir, files = bronze(
        columns,
        [("1", "Late", "E7", "open", "2026-12-01 10:00:00"), ("2", "Lost", "E7", "no such status", None)],
    )
    rows = run(plan, workdir, files, keys=keys)
    assert {r["v_assignee_employee_id"] for r in rows} == {
        record("employee", "staff", keyed_pk(keys.identity, "E7"))
    }
    assert rows[0]["id"] == record("ticket", "order_items", "1")  # the ticket's own ID is not keyed
    assert "E7" not in json.dumps([rows, made.document()], default=str)
    with pytest.raises(TransformError, match="the tenant's keys are needed"):
        plan.arguments(["x"])


@pytest.mark.parametrize(
    "parent",
    [
        ParentSpec(frozenset({"party"}), 'trim(col("0"))', False),  # makes no order
        ParentSpec(frozenset({"order"}), 'col("0")', False),  # makes its key another way
        ParentSpec(frozenset({"order", "employee"}), 'trim(col("0"))', True),  # its IDs are keyed
    ],
)
def test_a_link_its_parent_no_longer_fits(parent: ParentSpec, bronze: Any, run: Any) -> None:
    why = "/fields/order_id: the mapping of orders makes no order with a key like this one"
    with pytest.raises(TransformError, match=why):
        compiled(LINE, parents={"orders": parent}, trial=True)
    made = compiled(LINE, parents={"orders": parent})  # a load goes on, and points at nothing
    assert made.broken == ("/fields/order_id",)
    workdir, files = bronze(COLUMNS, [("1", "5001", "7", "2")])
    (line,) = run(made.entities[0], workdir, files)
    assert line["v_order_id"] is None and line["reasons"] == ["required:order_id"]
    assert line["shown"][0] == "5001" and line["v_product_id"] == record("product", "products", "7")


@pytest.mark.parametrize(
    ("fields", "problem"),
    [
        ({"order_id": 'ref_of(product, "products", col("order_id"))'}, "does not fit this field"),
        ({"order_id": 'ref_of(order, "orders", "5001")'}, "the key of its ref_of reads no column"),
        ({"order_id": 'ref_of(order, "orders", col("nope"))'}, "nope"),
        ({"order_id": 'ref_of(order, "orders", cast(col("order_id"), int))'}, "/fields/order_id"),
        ({"order_id": 'ref_of(order, "Orders", col("order_id"))'}, "not a stream's name"),
        ({"order_id": 'ref_of(order, "orders")'}, "write ref_of"),
        ({"order_id": "ref(order)"}, "this spec creates no order"),
        ({"sku": 'ref_of(order, "orders", col("order_id"))'}, "does not fit this field"),
        ({"sku": 'trim(ref_of(order, "orders", col("order_id")))'}, "/fields/sku"),
        ({"attributes.x": 'ref_of(order, "orders", col("order_id"))'}, "/fields/attributes.x"),
    ],
)
def test_links_that_do_not_compile(fields: dict[str, str], problem: str) -> None:
    good = {"order_id": 'ref_of(order, "orders", col("order_id"))'}
    with pytest.raises(TransformError, match=problem):
        compiled(spec("order_line", **(good | fields)))


def test_only_a_v3_spec_has_them() -> None:
    with pytest.raises(TransformError, match=r"/fields/order_id: ref_of needs mapping_spec_version 3\.0"):
        compiled(LINE | {"mapping_spec_version": "2.0"})


def test_what_a_mapping_makes_for_others() -> None:
    parent = spec("order", number='col("no")') | {
        "source_pk": 'trim(col("no"))',
        "also_creates": ["party"],
        "child_mappings": {"party": {"fields": {"display_name": {"expr": 'col("who")'}}}},
    }
    assert parent_spec(parent) == ORDERS
    staff = spec("employee", full_name='col("name")')
    assert parent_spec(staff) == ParentSpec(frozenset({"employee"}), 'trim(col("0"))', True)
    # a key made from the column of a secret field is keyed too (ADR-0069)
    pan = spec("identifier", kind='"PAN"', secret_value='col("pan")') | {"source_pk": 'col("pan")'}
    assert parent_spec(pan) == ParentSpec(frozenset({"identifier"}), 'col("0")', True)
    assert parent_spec(parent | {"source_pk": "no_such("}) is None


def test_the_streams_a_spec_refers_to() -> None:
    assert linked_streams(LINE) == {"orders", "products"}
    assert linked_streams(spec("order", number='col("no")')) == set()
    for broken in ({}, {"source_pk": 1}, [], {"source_pk": "x(", "fields": {"a": {"expr": "ref_of(a)"}}}):
        assert linked_streams(broken) == set()  # type: ignore[arg-type]

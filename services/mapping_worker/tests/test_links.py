"""Links between a source's tables, from the foreign keys it declares (ADR-0193): what each reference field gets, how
sure that is, and what a person's decision about one table does to the tables that refer to it.

``DATABASES`` are typical databases of small businesses, their tables profiled by hand. A column is written
``name:type[:what its values are]``: ``u`` for one value a row, ``enum`` for a few values, else a semantic type. A table
names its key and its foreign keys, as the source's own catalogue does.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import replace
from typing import Any, Final

import pytest

from dcs_cbm.model import EntityDef
from mapping_worker import links
from mapping_worker.calibration import Calibration
from mapping_worker.classify import classify
from mapping_worker.facts import Column, Dataset, ForeignKey, Link, Locale
from mapping_worker.links import SURE, UNSURE, Parent, applied, awaited, references, relinked, resolved
from mapping_worker.proposal import FieldProposal, Proposal
from mapping_worker.rules import draft
from mapping_worker.similarity import EntityIndex
from mapping_worker.spec import Decision, choose

TYPES: Final = {
    "int": ("integer", None),
    "text": ("text", None),
    "date": ("date", "%Y-%m-%d"),
    "ts": ("datetime", "ISO 8601"),
    "dec": ("decimal", None),
    "bool": ("boolean", None),
}
ROWS: Final = 400


def column(written: str) -> Column:
    name, kind, *rest = written.split(":")
    inferred, form = TYPES[kind]
    said = rest[0] if rest else ""
    distinct = {"u": ROWS, "enum": 4}.get(said, 390)
    return Column(name, inferred, 0, distinct, format=form, semantic=None if said in ("", "u") else said)


def table(name: str, columns: str, key: str, *foreign: tuple[str, str, str]) -> Dataset:
    """``foreign``: (columns, the table they refer to, that table's columns)."""
    return Dataset(
        dataset_id="0b9e6c1a-4f2d-4c1e-9a7b-3d5e8f1a2b3c",
        name=name,
        source_id="src_db",
        stream=name,
        row_count=ROWS,
        scanned_rows=ROWS,
        columns=tuple(column(c) for c in columns.split()),
        key=tuple(key.split()),
        foreign=tuple(ForeignKey(tuple(c.split()), to, tuple(r.split())) for c, to, r in foreign),
    )


def to(parent: str, column: str | None = None) -> tuple[str, str, str]:
    """A foreign key to a table's ``id``, from ``<parent, singular>_id`` unless ``column`` names another."""
    return (column or f"{parent.removesuffix('s')}_id", parent, "id")


SHOP: Final = (
    table(
        "customers",
        "id:int:u full_name:text:person_name email:text:email phone:text:phone city:text created_at:ts updated_at:ts",
        "id",
    ),
    table(
        "orders",
        "id:int:u customer_id:int order_number:text:u ordered_at:ts status:text:enum total_amount:dec "
        "currency:text:enum updated_at:ts",
        "id",
        to("customers"),
    ),
    table(
        "order_items",
        "order_id:int line_no:int sku:text product_name:text quantity:int unit_price:dec line_total:dec",
        "order_id line_no",
        to("orders"),
    ),
    table(
        "invoices",
        "id:int:u invoice_number:text:u customer_id:int issued_on:date due_on:date status:text:enum total_amount:dec "
        "tax_amount:dec currency:text:enum updated_at:ts",
        "id",
    ),
    table(
        "payments",
        "id:int:u invoice_id:int amount:dec currency:text:enum method:text:enum status:text:enum paid_at:ts "
        "reference:text:u updated_at:ts",
        "id",
        to("invoices"),
    ),
)
NORTHWIND: Final = (
    table("categories", "category_id:int:u category_name:text description:text", "category_id"),
    table(
        "suppliers",
        "supplier_id:int:u company_name:text contact_name:text:person_name city:text country:text phone:text:phone",
        "supplier_id",
    ),
    table(
        "products",
        "product_id:int:u product_name:text:u supplier_id:int category_id:int unit_price:dec units_in_stock:int "
        "discontinued:bool",
        "product_id",
        ("supplier_id", "suppliers", "supplier_id"),
        ("category_id", "categories", "category_id"),
    ),
    table(
        "customers",
        "customer_id:text:u company_name:text contact_name:text:person_name address:text city:text country:text "
        "phone:text:phone",
        "customer_id",
    ),
    table("shippers", "shipper_id:int:u company_name:text phone:text:phone", "shipper_id"),
    table(
        "orders",
        "order_id:int:u customer_id:text employee_id:int order_date:date shipped_date:date ship_via:int freight:dec "
        "ship_city:text ship_country:text",
        "order_id",
        ("customer_id", "customers", "customer_id"),
        ("ship_via", "shippers", "shipper_id"),
    ),
    table(
        "order_details",
        "order_id:int product_id:int unit_price:dec quantity:int discount:dec",
        "order_id product_id",
        ("order_id", "orders", "order_id"),
        ("product_id", "products", "product_id"),
    ),
)
CLINIC: Final = (
    table("patients", "id:int:u name:text:person_name phone:text:phone dob:date gender:text:enum", "id"),
    table("doctors", "id:int:u name:text:person_name speciality:text phone:text:phone", "id"),
    table("branches", "id:int:u branch_name:text city:text", "id"),
    table(
        "appointments",
        "id:int:u patient_id:int doctor_id:int branch_id:int starts_at:ts ends_at:ts status:text:enum",
        "id",
        to("patients"),
        to("doctors"),
        to("branches", "branch_id"),
    ),
    table(
        "bills",
        "id:int:u patient_id:int bill_no:text:u bill_date:date total:dec paid:dec",
        "id",
        to("patients"),
    ),
    table(
        "bill_items", "id:int:u bill_id:int description:text qty:int rate:dec amount:dec", "id", to("bills")
    ),
)
STAFF: Final = (
    table("departments", "id:int:u name:text", "id"),
    table(
        "employees",
        "id:int:u employee_code:text:u full_name:text:person_name department_id:int manager_id:int "
        "date_of_joining:date",
        "id",
        to("departments"),
        to("employees", "manager_id"),
    ),
    table(
        "attendance",
        "id:int:u employee_id:int date:date status:text:enum hours:dec",
        "id",
        to("employees"),
    ),
)
DOCUMENTS: Final = (
    table(
        "orders",
        "_id:text:u customer:text status:text:enum total:dec orderedAt:ts updatedAt:ts",
        "_id",
    ),
    table(
        "orders-items",
        "_key:text:u _parent_key:text sku:text name:text qty:int price:dec",
        "_key",
        ("_parent_key", "orders", "_id"),
    ),
)
PETS: Final = (
    table("customers", "id:int:u full_name:text:person_name email:text:email phone:text:phone", "id"),
    table("customer_pets", "id:int:u customer_id:int name:text species:text:enum", "id", to("customers")),
)
DATABASES: Final[dict[str, Iterable[Dataset]]] = {
    "shop": SHOP,
    "northwind": NORTHWIND,
    "clinic": CLINIC,
    "staff": STAFF,
    "documents": DOCUMENTS,
    "pets": PETS,
}

# the references each table's mapping has, by schema and table; a table not listed has none
REFERENCES: Final[dict[tuple[str, str], dict[str, str]]] = {
    ("shop", "orders"): {"order.party_id": 'ref_of(party, "customers", trim(col("customer_id")))'},
    ("shop", "order_items"): {"order_line.order_id": 'ref_of(order, "orders", trim(col("order_id")))'},
    ("shop", "payments"): {"payment.invoice_id": 'ref_of(invoice, "invoices", trim(col("invoice_id")))'},
    ("northwind", "orders"): {
        "order.party_id": 'ref_of(party, "customers", trim(col("customer_id")))',
        "order.person_id": 'ref_of(person, "customers", trim(col("customer_id")))',
    },
    ("northwind", "order_details"): {
        "order_line.order_id": 'ref_of(order, "orders", trim(col("order_id")))',
        "order_line.product_id": 'ref_of(product, "products", trim(col("product_id")))',
    },
    ("clinic", "appointments"): {
        "booking.person_id": 'ref_of(person, "patients", trim(col("patient_id")))',
        "booking.location_id": 'ref_of(location, "branches", trim(col("branch_id")))',
    },
    ("clinic", "bill_items"): {"bill_line.bill_id": 'ref_of(bill, "bills", trim(col("bill_id")))'},
    ("staff", "employees"): {
        "employee.department_id": 'ref_of(department, "departments", trim(col("department_id")))',
        "employee.manager_employee_id": 'ref_of(employee, "employees", trim(col("manager_id")))',
    },
    ("staff", "attendance"): {
        "attendance_daily.employee_id": 'ref_of(employee, "employees", trim(col("employee_id")))'
    },
    ("documents", "orders-items"): {
        "order_line.order_id": 'ref_of(order, "orders", trim(col("_parent_key")))'
    },
}
# the detail tables that go live without a person: what DCS is for
ACCEPTED: Final = {
    ("shop", "orders"),
    ("shop", "order_items"),
    ("shop", "payments"),
    ("northwind", "order_details"),
    ("clinic", "appointments"),
    ("staff", "employees"),
    ("staff", "attendance"),
}


def mapped(
    tables: Iterable[Dataset], entities: dict[str, EntityDef], dictionary: dict[str, Any], index: EntityIndex
) -> dict[str, Decision | None]:
    """Each table mapped by the rules, once those it refers to are: a parent that waits for a person is one DCS does
    not know yet."""
    calibration = Calibration.load()
    made: dict[str, Parent] = {}
    out: dict[str, Decision | None] = {}
    for data in tables:
        data = replace(data, links=resolved(data, made, entities)[0])
        choice = classify(data, entities, index.similarities(data), calibration)
        rule = draft(choice, data, entities, Locale("IN", "INR"))
        found = out[data.name] = rule and choose(
            None,
            rule,
            data,
            version=1,
            threshold=0.9,
            tenant_id="t_abcdefghij",
            entities=entities,
            dictionary=dictionary,
            zone="Asia/Kolkata",
        )
        if found:
            columns = {c.original_name or c.name: c.name for c in data.columns}
            made[data.name] = Parent(found.document, columns, found.status == "AUTO_ACCEPTED")
    return out


@pytest.mark.parametrize("schema", DATABASES)
def test_typical_databases_are_linked_by_their_foreign_keys(
    schema: str, entities: dict[str, EntityDef], dictionary: dict[str, Any], index: EntityIndex
) -> None:
    for name, decision in mapped(DATABASES[schema], entities, dictionary, index).items():
        written = {
            f"{entity}.{field}": found.expr
            for entity, field, found in (decision.proposal.entries() if decision else ())
            if links.linked(found.expr)
        }
        assert written == REFERENCES.get((schema, name), {}), name
        if decision is not None:
            version = decision.document["mapping_spec_version"]
            assert (version == "3.0") == bool(written), name
            assert not [p for p in decision.problems if "ref" in p and "required" not in p], name
        if (schema, name) in ACCEPTED:
            assert decision is not None and (decision.status, decision.problems) == ("AUTO_ACCEPTED", ()), (
                name
            )


# What each foreign key becomes -------------------------------------------------------------------------------


def spec(target: str, key: str = 'trim(col("id"))', *also: str, **fields: str) -> dict[str, Any]:
    """A stored mapping, as far as links read it."""
    doc: dict[str, Any] = {
        "mapping_spec_version": "1.0",
        "target_entity": target,
        "source_pk": key,
        "fields": {name: {"expr": expr, "confidence": 1.0} for name, expr in fields.items()},
    }
    if also:
        doc |= {"also_creates": list(also), "child_mappings": {c: {"fields": {}} for c in also}}
    return doc


ID: Final = {"id": "id"}
ORDERS: Final = Link("orders", ("order_id",), ("order",), 'trim(col("order_id"))')
CUSTOMERS: Final = Link("customers", ("customer_id",), ("party",), 'trim(col("customer_id"))')


def test_a_foreign_key_becomes_a_link_to_what_its_table_makes(entities: dict[str, EntityDef]) -> None:
    items = table("order_items", "order_id:int product_id:int note:text", "", to("orders"), to("products"))
    found, notes = resolved(
        items, {"orders": Parent(spec("order", 'trim(col("id"))', "party"), ID)}, entities
    )
    assert found == (replace(ORDERS, entities=("order", "party")),)
    assert notes == ("'product_id': refers to 'products', which has no mapping to link to",)


def test_a_key_is_read_in_bronzes_names(entities: dict[str, EntityDef]) -> None:
    """The source calls the columns ``Order ID`` and ``Line No``, its tables' Bronze ``order_id`` and ``line_no``."""
    notes_of = replace(
        table("notes", "of_order:int of_line:int note:text", ""),
        foreign=(ForeignKey(("of_order", "of_line"), "lines", ("Order ID", "Line No")),),
    )
    parent = Parent(
        spec("order_line", 'concat(trim(col("order_id")), "|", trim(col("line_no")))'),
        {"Order ID": "order_id", "Line No": "line_no"},
    )
    [link], notes = resolved(notes_of, {"lines": parent}, entities)
    assert (link.columns, notes) == (("of_order", "of_line"), ())
    assert link.key == 'concat(trim(col("of_order")), "|", trim(col("of_line")))'


@pytest.mark.parametrize(
    "parent",
    [
        Parent(spec("order", 'trim(col("order_number"))'), {"id": "id", "order_number": "order_number"}),
        Parent(spec("order", 'concat(trim(col("shop")), "|", trim(col("id")))'), ID | {"shop": "shop"}),
        Parent(spec("order"), {"number": "number"}),  # its dataset no longer has the column
        Parent(spec("order", "not an expression ("), ID),
    ],
    ids=["another key", "a wider key", "a column gone", "unreadable"],
)
def test_a_table_told_apart_another_way_gives_no_link(parent: Parent, entities: dict[str, EntityDef]) -> None:
    found, notes = resolved(
        table("order_items", "order_id:int", "", to("orders")), {"orders": parent}, entities
    )
    assert found == ()
    assert notes == ("'order_id': refers to 'orders', whose mapping tells its rows apart another way",)


@pytest.mark.parametrize(
    ("stream", "target", "entities_made", "sure"),
    [
        ("customers", "employee", ("party",), True),  # a table called customers holds parties
        ("sales-customers", "employee", ("party",), True),  # with its schema before it
        ("customers", "party", ("party", "person"), True),
        ("users", "employee", ("employee",), False),  # nobody can say yet
        ("tbl_x", "party", ("party",), False),
    ],
)
def test_a_table_a_person_has_yet_to_decide_about_is_read_by_its_name(
    stream: str,
    target: str,
    entities_made: tuple[str, ...],
    sure: bool,
    entities: dict[str, EntityDef],
) -> None:
    also = entities_made[1:]
    parent = Parent(spec(target, 'trim(col("id"))', *also), ID, known=False)
    data = table("orders", "id:int:u buyer_id:int", "id", ("buyer_id", stream, "id"))
    [link], _ = resolved(data, {stream: parent}, entities)
    assert (link.entities, link.sure) == (entities_made, sure)


# Which field a link fills ------------------------------------------------------------------------------------


def of(
    entity: str,
    data: Dataset,
    found: Iterable[Link],
    entities: Mapping[str, EntityDef],
    skip: tuple[str, ...] = (),
) -> dict[str, tuple[str, float]]:
    made = references(entities[entity], tuple(found), data, entities, skip)
    return {name: (link.columns[0], confidence) for name, (link, confidence) in made.items()}


def two(entity: str, *columns: str, sure: bool = True) -> tuple[Link, ...]:
    return tuple(Link("customers", (c,), (entity,), f'trim(col("{c}"))', sure) for c in columns)


def test_the_only_one_it_can_be_is_sure(entities: dict[str, EntityDef]) -> None:
    data = table("rows", "order_id:int parent:int", "")
    assert of("order_line", data, [ORDERS], entities) == {"order_id": ("order_id", SURE)}
    odd = replace(
        ORDERS, columns=("parent",)
    )  # required, one of its kind and one link: nothing else it can mean
    assert of("order_line", data, [odd], entities) == {"order_id": ("parent", SURE)}
    assert of("order_line", data, [ORDERS], entities, ("order_id",)) == {}


def test_a_customer_is_a_party_and_a_carrier_is_not_a_customer(entities: dict[str, EntityDef]) -> None:
    data = table("orders", "id:int:u customer_id:int ship_via:int", "id")
    assert of("order", data, two("party", "customer_id"), entities) == {"party_id": ("customer_id", SURE)}
    assert of("order", data, two("party", "ship_via", "customer_id"), entities) == {
        "party_id": ("customer_id", SURE)
    }


def test_an_order_with_one_party_that_no_name_calls_a_customer_is_a_persons_to_check(
    entities: dict[str, EntityDef],
) -> None:
    """``party_id`` is what an order means little without: the one party it names is proposed, and a person looks."""
    data = table("orders", "id:int:u via:int route:int", "id")
    assert of("order", data, two("party", "via"), entities) == {"party_id": ("via", UNSURE)}
    assert of("order", data, two("party", "via", "route"), entities) == {}  # which of the two, nobody can say


def test_what_an_optional_field_does_not_name_is_left_out(entities: dict[str, EntityDef]) -> None:
    data = table("shifts", "id:int:u employee_id:int approved_by:int", "id")
    staff = two("employee", "employee_id", "approved_by")
    assert of("department", data, staff[1:], entities) == {}  # its head? nothing says so
    assert of("booking", data, staff, entities) == {"employee_id": ("employee_id", SURE)}


def test_two_that_are_named_alike_are_a_persons_to_tell_apart(entities: dict[str, EntityDef]) -> None:
    data = table("lines", "order_id:int order_ref:int from_order:int to_order:int", "")
    for columns in (("order_id", "order_ref"), ("from_order", "to_order")):
        found = of("order_line", data, two("order", *columns), entities)
        assert found == {"order_id": (columns[0], UNSURE)}  # required: one is proposed, for a person to check


def test_an_undecided_table_fills_only_what_a_record_cannot_be_without(
    entities: dict[str, EntityDef],
) -> None:
    data = table("orders", "id:int:u customer_id:int order_id:int", "id")
    assert of("order", data, two("party", "customer_id", sure=False), entities) == {}
    assert of("order_line", data, two("order", "order_id", sure=False), entities) == {
        "order_id": ("order_id", UNSURE)
    }


def test_the_items_of_a_document_are_in_it(entities: dict[str, EntityDef]) -> None:
    """``_parent_key`` says nothing: the list's stream does (``orders-items`` is in ``orders``)."""
    data = table("orders-items", "_key:text:u _parent_key:text", "_key")
    link = Link("orders", ("_parent_key",), ("order",), 'trim(col("_parent_key"))')
    assert of("order_line", data, [link], entities) == {"order_id": ("_parent_key", SURE)}
    assert of("shipment", data, [link], entities) == {"order_id": ("_parent_key", SURE)}


# A proposal with its links -----------------------------------------------------------------------------------


def proposal(
    target: str,
    fields: Mapping[str, Mapping[str, str]],
    *,
    key: str = 'trim(col("id"))',
    proposer: str = "llm:zai.glm-5:map_fields@v4",
) -> Proposal:
    written = {e: {n: FieldProposal(x, 0.95) for n, x in f.items()} for e, f in fields.items()}
    return Proposal(proposer, target, tuple(e for e in fields if e != target), key, 1.0, 0.95, written)


ORDERS_TABLE: Final = replace(
    table("orders", "id:int:u customer_id:int customer_name:text placed:ts", "id", to("customers")),
    links=(CUSTOMERS,),
)


def test_a_proposals_target_gets_the_sources_references(entities: dict[str, EntityDef]) -> None:
    """The model made a party of every order, named after it: the table of customers makes that record."""
    given = proposal(
        "order",
        {
            "order": {"ordered_at": 'col("placed")', "party_id": "ref(party)"},
            "party": {"name": 'col("customer_name")'},
        },
    )
    found = applied(given, ORDERS_TABLE, entities)
    assert found is not None
    assert found.fields["order"]["party_id"] == FieldProposal(
        'ref_of(party, "customers", trim(col("customer_id")))', SURE
    )
    assert (found.children, set(found.fields)) == ((), {"order"})
    assert found.notes == (
        "order.party_id: the row of 'customers' that 'customer_id' names, by the source's foreign key",
        "party: not created for each row, as the table it refers to makes that record",
    )
    assert links.used(found) and not links.used(given)
    assert applied(found, ORDERS_TABLE, entities) == found  # written once


def test_a_child_that_still_belongs_to_the_row_stays(entities: dict[str, EntityDef]) -> None:
    given = proposal(
        "order",
        {
            "order": {"ordered_at": 'col("placed")', "party_id": "ref(party)", "person_id": "ref(person)"},
            "party": {"name": 'col("customer_name")'},
            "person": {"full_name": 'col("customer_name")', "party_id": "ref(party)"},
        },
    )
    found = applied(given, ORDERS_TABLE, entities)
    assert found is not None
    assert set(found.children) == {"party", "person"}  # the person is of the party this row makes
    assert found.fields["person"]["party_id"].expr == "ref(party)"
    assert links.linked(found.fields["order"]["party_id"].expr)


def test_a_child_of_the_target_never_refers_to_another_rows_target(entities: dict[str, EntityDef]) -> None:
    """A shipment made by an order's row is of that order, though the row names another order (a replacement)."""
    data = replace(
        table("orders", "id:int:u order_id:int carrier:text", "id", ("order_id", "orders_old", "id")),
        links=(replace(ORDERS, stream="orders_old"),),
    )
    given = proposal("order", {"order": {}, "shipment": {"carrier": 'col("carrier")'}})
    found = applied(given, data, entities)
    assert found is not None and "order_id" not in found.fields["shipment"]
    assert found.notes == (
        "'order_id': refers to 'orders_old', but no field clearly holds it; it is kept with the attributes",
    )


def test_a_proposal_without_links_is_left_as_it_is(entities: dict[str, EntityDef]) -> None:
    given = proposal("order", {"order": {"ordered_at": 'col("placed")'}})
    assert applied(None, ORDERS_TABLE, entities) is None
    assert applied(given, replace(ORDERS_TABLE, foreign=(), links=()), entities) is given
    assert applied(given, replace(ORDERS_TABLE, links=()), entities) is given


def test_an_entity_the_cbm_does_not_have_is_left_for_the_validator(entities: dict[str, EntityDef]) -> None:
    given = proposal("order", {"order": {}, "spaceship": {}})
    found = applied(given, ORDERS_TABLE, entities)
    assert found is not None and found.fields["spaceship"] == {}


def test_a_table_that_refers_to_itself(entities: dict[str, EntityDef]) -> None:
    data = table("staff", "id:int:u full_name:text manager_id:int", "id", to("staff", "manager_id"))
    given = proposal("employee", {"employee": {}})
    found = applied(given, data, entities)
    assert found is not None
    assert found.fields["employee"] == {
        "manager_employee_id": FieldProposal('ref_of(employee, "staff", trim(col("manager_id")))', SURE)
    }
    by_code = replace(given, source_pk='trim(col("full_name"))')  # its rows are told apart another way
    assert applied(by_code, data, entities) is by_code


# After a person's decision -----------------------------------------------------------------------------------

BY_CUSTOMER: Final = 'ref_of(party, "customers", trim(col("customer_id")))'


def test_a_reference_that_only_the_decision_made_clear_is_written(entities: dict[str, EntityDef]) -> None:
    doc = spec("order", ordered_at='col("placed")')
    found = relinked(doc, ORDERS_TABLE, "customers", entities)
    assert found is not None
    assert found["fields"] == doc["fields"] | {"party_id": {"expr": BY_CUSTOMER, "confidence": SURE}}
    assert (found["mapping_spec_version"], doc["mapping_spec_version"]) == ("3.0", "1.0")
    assert relinked(found, ORDERS_TABLE, "customers", entities) is None  # it is so already
    assert relinked(doc, ORDERS_TABLE, "suppliers", entities) is None  # another table's decision


def test_a_reference_to_what_the_table_does_not_hold_goes(entities: dict[str, EntityDef]) -> None:
    """The draft took ``customers`` for parties; a person said they are people."""
    doc = spec("order", ordered_at='col("placed")', party_id=BY_CUSTOMER)
    people = replace(ORDERS_TABLE, links=(replace(CUSTOMERS, entities=("person",)),))
    found = relinked(doc, people, "customers", entities)
    assert found is not None
    assert set(found["fields"]) == {"ordered_at", "person_id"}
    assert found["fields"]["person_id"]["expr"] == 'ref_of(person, "customers", trim(col("customer_id")))'
    gone = relinked(
        doc, replace(ORDERS_TABLE, links=()), "customers", entities
    )  # rejected, or keyed otherwise
    assert gone is not None and set(gone["fields"]) == {"ordered_at"}


def test_what_a_person_must_say_is_not_written_or_taken_away(entities: dict[str, EntityDef]) -> None:
    lines = replace(
        table("order_items", "order_id:int qty:int via:int", "", to("orders")),
        links=(replace(ORDERS, entities=("quote",)),),
    )
    kept = spec("order_line", order_id='ref_of(order, "orders", trim(col("order_id")))')
    assert relinked(kept, lines, "orders", entities) is None  # required: without it there is no line
    unsure = replace(ORDERS_TABLE, links=two("party", "placed"))  # no name says that this is the customer
    assert relinked(spec("order"), unsure, "customers", entities) is None
    own_party = spec("order", 'trim(col("id"))', "party", party_id="ref(party)")
    assert relinked(own_party, ORDERS_TABLE, "customers", entities) is None  # it has one, of its own row


def test_a_childs_reference_follows_too(entities: dict[str, EntityDef]) -> None:
    doc = spec("order", 'trim(col("id"))', "shipment", "spaceship")
    bookings = Link("bookings", ("customer_id",), ("order",), 'trim(col("customer_id"))')
    data = replace(ORDERS_TABLE, links=(bookings,))
    assert relinked(doc, data, "bookings", entities) is None  # the shipment is of this row's order


# Which tables wait -------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("stream", "keys", "waits"),
    [
        ("orders", [("orders", "customers"), ("lines", "orders")], {"customers"}),
        ("staff", [("staff", "staff")], set()),  # never for itself
        ("a", [("a", "b"), ("b", "a")], set()),  # a circle: the earlier name goes first
        ("b", [("a", "b"), ("b", "a")], {"a"}),
        ("a", [("a", "b"), ("b", "c"), ("c", "a"), ("a", "z")], {"z"}),
        ("b", [("a", "b"), ("b", "c"), ("c", "a"), ("c", "d"), ("d", "c")], set()),
        ("c", [("a", "b"), ("b", "c"), ("c", "a"), ("c", "d"), ("d", "c")], {"a"}),
        ("orders", [], set()),
    ],
)
def test_no_two_tables_wait_for_each_other(stream: str, keys: list[tuple[str, str]], waits: set[str]) -> None:
    assert awaited(stream, keys) == waits


def test_in_every_circle_somebody_goes_first() -> None:
    """Every table of a graph is mapped in the end: those that wait never wait in a circle."""
    names = "abcde"
    edges = [(a, b) for a in names for b in names]
    for picked in range(1, 1 << 12, 7):
        keys = [e for i, e in enumerate(edges) if (picked * 2654435761 >> i) & 1]
        left = {n: awaited(n, keys) for n in names}
        while ready := {n for n, w in left.items() if not w & set(left)}:
            left = {n: w for n, w in left.items() if n not in ready}
        assert not left, keys


def test_what_no_name_can_tell_apart_is_left_out(entities: dict[str, EntityDef]) -> None:
    """Two columns both called the order: an optional reference is no guess's to fill, and nothing a stream without a
    name says helps."""
    data = table("payments", "id:int:u order_id:int order_no:int", "id")
    assert of("payment", data, two("order", "order_id", "order_no"), entities) == {}
    nameless = Link("--", ("_parent_key",), ("order",), 'trim(col("_parent_key"))')
    assert of("shipment", table("--x", "_parent_key:text", ""), [nameless], entities) == {
        "order_id": ("_parent_key", UNSURE)
    }


@pytest.mark.parametrize("expr", ['col("x"', 'trim(col("x"))', "ref(order)"])
def test_what_is_no_link(expr: str) -> None:
    assert not links.linked(expr)

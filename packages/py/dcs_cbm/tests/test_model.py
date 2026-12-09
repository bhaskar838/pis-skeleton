"""The CBM framework: entities expand into the stored columns of §6.3, and every broken rule is reported."""

from __future__ import annotations

import datetime as dt
import decimal as dec
from typing import Annotated, Literal
from uuid import UUID

import pytest

from dcs_cbm import model as m
from dcs_cbm.entities import CBM, ENTITIES
from dcs_cbm.model import CbmError, CoreEntity, Domain, EntityKind, FieldType, Pii, build, qi

DIM = EntityKind.DIMENSION
FACT = EntityKind.FACT


def problems(*classes: type[CoreEntity]) -> list[str]:
    with pytest.raises(CbmError) as err:
        build(classes)
    return err.value.problems


@m.entity("thing", domain=Domain.GENERIC, kind=FACT, label="Thing", description="A thing.")
class Thing(CoreEntity):
    name: Annotated[str | None, m.text("Name.")] = None


def test_the_v1_entities_build() -> None:
    assert CBM.tables[:6] == ("party", "person", "identifier", "address", "location", "membership")
    assert len(CBM.tables) == 71 and {e.meta.domain for e in CBM.entities} == set(Domain)
    assert len(ENTITIES) == len(CBM.entities)
    with pytest.raises(KeyError):
        CBM.entity("nope")


def test_dimensions_get_history_columns_and_facts_do_not() -> None:
    party = CBM.entity("party")
    names = [c.name for c in party.columns]
    assert names[0] == "id"
    assert (
        names[-11:]
        == [
            "source_refs",
            "attributes",
            "src_created_at",
            "src_updated_at",
            "valid_from",
            "valid_to",
            "is_current",
            "ingested_at",
            "tps_version",
            "batch_id",
            "dq_score",
            "is_deleted",
        ][-11:]
    )
    assert party.is_dimension
    thing = build([Thing]).entity("thing")
    assert not thing.is_dimension
    assert {"valid_from", "valid_to", "is_current"}.isdisjoint(c.name for c in thing.columns)


def test_money_adds_base_amount_and_the_rate_next_to_currency() -> None:
    membership = CBM.entity("membership")
    names = [c.name for c in membership.columns]
    assert names[names.index("currency") + 1] == "fx_rate_to_base"
    assert names[names.index("fee_minor") + 1] == "fee_base_minor"
    fee = membership.field("fee_minor")
    assert [c.name for c in fee.columns] == ["fee_minor", "fee_base_minor"]
    assert membership.column("fee_base_minor").origin == "derived"
    assert membership.column("fx_rate_to_base").check == "fx_rate_to_base > 0"


def test_secrets_are_stored_encrypted_hashed_and_hinted() -> None:
    identifier = CBM.entity("identifier")
    secret = identifier.field("secret_value")
    assert secret.type is FieldType.SECRET
    enc, hmac, hint = secret.columns
    assert (enc.name, enc.sql_type, enc.pii, enc.api) == ("secret_value_enc", "bytea", Pii.SENSITIVE, False)
    assert (hmac.name, hmac.pii, hmac.api) == ("secret_value_hmac", Pii.SENSITIVE, False)
    assert (hint.name, hint.pii, hint.api) == ("secret_value_hint", Pii.PII, True)
    assert not any(c.view_eligible for c in secret.columns)


def test_types_checks_and_view_eligibility() -> None:
    party = CBM.entity("party")
    assert party.column("type").check == "type IN ('b2b', 'b2c', 'vendor', 'both', 'other')"
    assert party.column("type").values == ("b2b", "b2c", "vendor", "both", "other")
    assert party.column("type").ts_type == '"b2b" | "b2c" | "vendor" | "both" | "other"'
    assert party.column("country_code").sql_type == "char(2)"
    assert party.column("name").pii is Pii.PII and not party.column("name").view_eligible
    assert party.column("code").view_eligible
    assert not party.column("source_refs").view_eligible
    address = CBM.entity("address")
    assert address.column("latitude").sql_type == "numeric(9,6)"
    assert CBM.entity("membership").column("currency").check == "currency ~ '^[A-Z]{3}$'"


def test_reserved_words_are_quoted() -> None:
    assert qi("order") == '"order"'
    assert qi("orders") == "orders"

    @m.entity("order", domain=Domain.COMMERCE, kind=FACT, label="Order", description="An order.")
    class Order(CoreEntity):
        status: Annotated[Literal["open"] | None, m.enum("Status.")] = None
        user: Annotated[str | None, m.text("Who.")] = None

    order = build([Order]).entity("order")
    assert order.column("status").check == "status IN ('open')"
    assert order.column("user").name == "user"


def test_every_field_type_maps_to_a_column() -> None:
    @m.entity("sample", domain=Domain.GENERIC, kind=FACT, label="Sample", description="All types.")
    class Sample(CoreEntity):
        a: Annotated[str | None, m.text("A.")] = None
        b: Annotated[bool | None, m.boolean("B.")] = None
        c: Annotated[int | None, m.integer("C.")] = None
        d: Annotated[dec.Decimal | None, m.decimal("D.")] = None
        e: Annotated[dt.date | None, m.date("E.")] = None
        f: Annotated[dt.datetime | None, m.timestamp("F.")] = None
        g: Annotated[str | None, m.country("G.")] = None
        currency: Annotated[str | None, m.currency("Currency.")] = None
        h_id: Annotated[UUID | None, m.ref("sample", "H.")] = None
        i_minor: Annotated[int | None, m.money("I.")] = None
        j: Annotated[str | None, m.secret("J.")] = None
        k: Annotated[Literal["x", "y"] | None, m.enum("K.")] = None

    sample = build([Sample]).entity("sample")
    types = {c.name: (c.sql_type, c.ts_type) for c in sample.columns}
    assert types["a"] == ("text", "string")
    assert types["b"] == ("boolean", "boolean")
    assert types["c"] == ("bigint", "number")
    assert types["d"] == ("numeric", "string")
    assert types["e"] == ("date", "string")
    assert types["f"] == ("timestamptz", "string")
    assert types["g"] == ("char(2)", "string")
    assert types["currency"] == ("char(3)", "string")
    assert types["h_id"] == ("uuid", "string")
    assert types["i_minor"] == ("bigint", "number")
    assert types["j_enc"] == ("bytea", "string")
    assert types["k"] == ("text", '"x" | "y"')
    assert sample.field("g").spec.semantic == "country"


def test_a_class_without_the_decorator() -> None:
    class Bare(CoreEntity):
        name: Annotated[str | None, m.text("Name.")] = None

    assert problems(Bare) == ["Bare: missing the @entity decorator"]


def test_entity_level_rules() -> None:
    @m.entity(
        "Bad-Name",
        domain=Domain.GENERIC,
        kind=FACT,
        label=" ",
        description="",
        synonyms=("Upper", " x", "a", "a"),
    )
    class Bad(CoreEntity):
        pass

    found = problems(Bad)
    assert "Bad-Name: table names are lower snake case, at most 40 characters" in found
    assert "Bad-Name: the label is empty" in found
    assert "Bad-Name: the description must have 1 to 400 characters" in found
    assert "Bad-Name: synonym 'Upper' must be lower case without outer spaces" in found
    assert "Bad-Name: synonym ' x' must be lower case without outer spaces" in found
    assert "Bad-Name: duplicate synonyms" in found
    assert "Bad-Name: an entity needs at least one business field" in found


def test_two_entities_with_one_table() -> None:
    @m.entity("thing", domain=Domain.GENERIC, kind=FACT, label="Other", description="Another thing.")
    class Other(CoreEntity):
        name: Annotated[str | None, m.text("Name.")] = None

    assert "thing: two entities use this table name" in problems(Thing, Other)


def test_field_rules() -> None:
    @m.entity("bad", domain=Domain.GENERIC, kind=FACT, label="Bad", description="Bad fields.")
    class Bad(CoreEntity):
        plain: str | None = None
        batch_id: Annotated[str | None, m.text("Common name.")] = None
        amount_base_minor: Annotated[int | None, m.integer("Reserved suffix.")] = None
        given: Annotated[str | None, m.text("Has a default.")] = "x"
        no_semantic: Annotated[str | None, m.text("Bad semantic.", semantic="Email")] = None
        wrong: Annotated[int | None, m.text("Wrong annotation.")] = None
        status: Annotated[str | None, m.enum("Not a Literal.")] = None
        level: Annotated[Literal["High"] | None, m.enum("Bad value.")] = None
        price: Annotated[int | None, m.money("No _minor and no currency.")] = None
        cost_minor: Annotated[int | None, m.money("No currency field.")] = None
        money: Annotated[str | None, m.currency("Named wrong.")] = None
        owner: Annotated[UUID | None, m.ref("nowhere", "Bad ref.")] = None
        loose: Annotated[str | None, m.text("Sensitive, but not a secret.", pii=Pii.SENSITIVE)] = None
        ratio: Annotated[dec.Decimal | None, m.decimal("Bad precision.", precision=40, scale=2)] = None
        Camel: Annotated[str | None, m.text("Bad name.")] = None
        required_str: Annotated[str, m.text("Not optional.")] = None  # type: ignore[assignment]
        mixed: Annotated[str | int | None, m.text("Two types.")] = None

    found = problems(Bad)
    expected = [
        "bad.plain: needs exactly one CBM field description in Annotated[...]",
        "bad.batch_id: the name is a common column",
        "bad.amount_base_minor: names ending in _base_minor, _enc, _hmac, _hint are reserved",
        "bad.given: business fields default to None",
        "bad.no_semantic: semantic types are lower snake case",
        "bad.wrong: a text field is annotated str | None",
        "bad.status: an enum is annotated Literal[...] | None",
        "bad.level: enum values are lower snake case strings",
        "bad.price: money fields end in _minor",
        "bad.cost_minor: an entity with money needs a currency field",
        "bad.money: the currency field is named currency",
        "bad.owner: refers to 'nowhere', which is not a CBM entity",
        "bad.owner: ref fields end in _id",
        "bad.loose: sensitive personal data is stored only in secret fields (§8.6)",
        "bad.ratio: precision 1 to 38 and scale 0 to precision",
        "bad.Camel: field names are lower snake case",
        "bad.required_str: a text field is annotated str | None",
        "bad.mixed: a text field is annotated str | None",
    ]
    for line in expected:
        assert line in found, line


def test_names_too_long_for_constraints() -> None:
    @m.entity("long", domain=Domain.GENERIC, kind=FACT, label="Long", description="Long names.")
    class Long(CoreEntity):
        a_field_name_long_enough_that_its_check_constraint_name_overflows: Annotated[
            str | None, m.text("L.")
        ] = None

    found = problems(Long)
    assert found == [
        "long.a_field_name_long_enough_that_its_check_constraint_name_overflows: the name is too long for its "
        "constraint and index names"
    ]


def test_names_near_derived_columns_are_allowed() -> None:
    @m.entity("clash", domain=Domain.GENERIC, kind=FACT, label="Clash", description="Clashing names.")
    class Clash(CoreEntity):
        currency: Annotated[str | None, m.currency("Currency.")] = None
        fee_minor: Annotated[int | None, m.money("Fee.")] = None
        fee: Annotated[str | None, m.secret("Makes fee_enc ...")] = None
        fee_enc_x: Annotated[str | None, m.text("Fine.")] = None

    assert build([Clash]).entity("clash").column("fee_enc").sql_type == "bytea"


def test_problems_join_into_the_message() -> None:
    err = CbmError(["a", "b"])
    assert str(err) == "a; b"

"""Names, facts and rule classification: which entity a row is, which others it also creates, how sure that is."""

from __future__ import annotations

from typing import Any

import pytest

from dcs_cbm.model import CbmField, EntityDef, FieldType
from mapping_worker import names
from mapping_worker.classify import SINGLE_COLUMN, classify, date_format, fit
from mapping_worker.facts import Column, Dataset, Locale


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("MemberID", "member id"),
        ("member_id", "member id"),
        ("Member-ID (Primary)", "member id primary"),
        ("  Mobile No. ", "mobile no"),
        ("XMLFile", "xml file"),
        ("", ""),
    ],
)
def test_headers_become_words(text: str, expected: str) -> None:
    assert names.words(text) == expected


def test_how_a_header_names_a_field() -> None:
    assert names.score(["Mobile No."], ["phone", "mobile no"]) == names.EXACT
    assert names.score(["E-mail"], ["email"]) == names.COMPACT
    assert names.score(["Member Mobile No"], ["mobile no"]) == names.CONTAINED
    assert names.score(["Member Name"], ["name"]) == 0.0  # one-word synonyms never match inside a header
    assert names.score(["---"], ["name", ""]) == 0.0
    # under a group: merged header rows, XML and JSON paths
    assert names.score(["Contact / Phone"], ["phone"]) == names.EXACT * names.GROUPED
    assert names.score(["Contact / E-mail"], ["email"]) == names.COMPACT * names.GROUPED
    assert names.score(["Amt/@Ccy"], ["ccy"]) == names.EXACT * names.GROUPED
    assert names.score(["geo.country"], ["country"]) == names.EXACT * names.GROUPED
    assert names.score(["Avg. CPC"], ["cpc"]) == 0.0  # a dot then a space shortens a word
    assert names.score(["Mobile No."], ["no"]) == 0.0
    assert names.score(["Phone / Phone"], ["phone"]) == names.EXACT * names.GROUPED


@pytest.mark.parametrize(
    ("word", "expected"),
    [("members", "member"), ("branches", "branch"), ("status", "status"), ("class", "class"), ("bus", "bus")],
)
def test_dataset_names_are_made_singular(word: str, expected: str) -> None:
    assert names.singular(word) == expected


def test_the_locale_picks_dsl_tables() -> None:
    assert (Locale("IN", "INR").amount_locale, Locale("IN", "INR").phone_region) == ("en_IN", "IN")
    assert Locale("de", "EUR").amount_locale == "de_DE"
    assert (Locale("ZZ", "USD").amount_locale, Locale("ZZ", "USD").phone_region) == ("en_US", None)


def test_columns_and_keys(make: Any) -> None:
    renamed = Column("member_id", "text", original_name="Member ID")
    assert renamed.names == ("member_id", "Member ID")
    assert Column("a", "text", original_name="a").names == ("a",)
    data: Dataset = make(Column("k", "text", 0, 99), Column("n", "text", 1, 100), rows=100)
    assert data.is_unique(data.column("k")) and not data.is_unique(data.column("n"))
    assert not make(Column("k", "text"), rows=0).is_unique(Column("k", "text"))


@pytest.mark.parametrize(
    ("column", "expected"),
    [
        (Column("d", "date", format="%d/%m/%Y"), ("%d/%m/%Y", 1.0)),
        (Column("d", "date", format="%d/%m/%Y", ambiguous=True), ("%d/%m/%Y", 0.7)),
        (Column("d", "datetime", format="%d/%m/%Y %H:%M:%S"), ("%d/%m/%Y", 0.9)),
        (Column("d", "datetime", format="%m/%d/%Y %I:%M %p"), ("%m/%d/%Y", 0.9)),
        (Column("d", "datetime", format="ISO 8601"), (None, 0.0)),
        (Column("d", "text"), (None, 0.0)),
    ],
)
def test_the_date_format_comes_from_the_profile(column: Column, expected: tuple[str | None, float]) -> None:
    assert date_format(column) == expected


@pytest.mark.parametrize(
    ("kind", "profiled", "expected"),
    [
        (FieldType.TEXT, "integer", 1.0),
        (FieldType.TEXT, "empty", 0.0),
        (FieldType.ENUM, "text", 0.9),
        (FieldType.BOOL, "boolean", 1.0),
        (FieldType.BOOL, "text", 0.0),
        (FieldType.INTEGER, "integer", 1.0),
        (FieldType.INTEGER, "decimal", 0.0),
        (FieldType.MONEY, "decimal", 1.0),
        (FieldType.MONEY, "text", 0.6),
        (FieldType.DECIMAL, "date", 0.0),
        (FieldType.TIMESTAMP, "datetime", 0.0),
        (FieldType.REF, "text", 0.0),
        (FieldType.SECRET, "text", 0.0),
    ],
)
def test_the_profiled_type_must_fit_the_field(kind: FieldType, profiled: str, expected: float) -> None:
    assert fit(CbmField(kind, "x"), Column("c", profiled)) == expected


def test_a_member_sheet_is_people_with_memberships(members: Dataset, entities: dict[str, EntityDef]) -> None:
    found = classify(members, entities)
    assert (found.target, found.children, found.confidence) == ("person", ("membership",), 1.0)
    person = found.fits["person"]
    assert {(m.field, m.column) for m in person.matches} == {
        ("full_name", "name"),
        ("email", "email"),
        ("phone_e164", "mobile_no"),
        ("code", "member_id"),
    }
    assert {m.field for m in found.fits["membership"].matches} == {
        "member_code",
        "plan_name",
        "start_date",
        "fee_minor",
    }
    assert person.score == 4.5  # four exact matches and the sheet's name ("members")


def test_the_entity_a_top_scorer_points_at_becomes_the_target(
    make: Any, entities: dict[str, EntityDef]
) -> None:
    """More plan columns than person columns: still people, each with a membership."""
    data = make(
        Column("Member Name", "text"),
        Column("Plan", "text"),
        Column("Fee", "decimal"),
        Column("Start Date", "date", format="%Y-%m-%d"),
        Column("Expiry", "date", format="%Y-%m-%d"),
        Column("Membership Status", "text"),
    )
    found = classify(data, entities)
    assert (found.target, found.children) == ("person", ("membership",))
    assert found.fits["membership"].score > found.fits["person"].score
    assert found.confidence <= SINGLE_COLUMN  # the person rests on one column (and a location ties with it)


def test_an_address_list_is_parties_with_addresses(make: Any, entities: dict[str, EntityDef]) -> None:
    """An address belongs to its party (``OWNERS``), though its reference to the party is not ``needed``."""
    data = make(
        Column("Address", "text"), Column("Postcode", "text"), Column("City", "text"), Column("Phone", "text")
    )
    found = classify(data, entities)
    assert found.fits["address"].score > found.fits["party"].score
    assert (found.target, found.children) == ("party", ("address",))


def test_a_fact_stays_the_target(make: Any, entities: dict[str, EntityDef]) -> None:
    """Orders that name their branch are orders, not branches, though an order points at its location (ADR-0059)."""
    data = make(
        Column("Order ID", "text"),
        Column("Order Total", "decimal"),
        Column("Channel", "text"),
        Column("Payment Method", "text"),
        Column("Branch Name", "text"),
    )
    found = classify(data, entities)
    assert found.fits["location"].columns - found.fits["order"].columns == {"Branch Name"}
    assert (found.target, found.children) == ("order", ())


def test_nothing_to_classify(make: Any, entities: dict[str, EntityDef]) -> None:
    found = classify(make(Column("zzz", "text"), Column("empty", "empty")), entities)
    assert (found.target, found.children, found.confidence, dict(found.fits)) == (None, (), 0.0, {})


def test_a_close_rival_lowers_the_confidence(make: Any, entities: dict[str, EntityDef]) -> None:
    """Name, e-mail and phone fit a customer account as well as a person: not sure which."""
    found = classify(make(Column("Name", "text"), Column("Email", "text"), Column("Phone", "text")), entities)
    assert found.target in ("party", "person")
    assert 0.5 <= found.confidence < 1.0


def test_common_fields_are_matched_too(make: Any, entities: dict[str, EntityDef]) -> None:
    found = classify(make(Column("Branch Name", "text"), Column("Deleted", "boolean")), entities)
    assert found.target == "location"
    assert [(m.field, m.column) for m in found.fits["location"].common] == [("is_deleted", "Deleted")]

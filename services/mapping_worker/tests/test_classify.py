"""Names, facts and rule classification: which entity a row is, which others it also creates, how sure that is."""

from __future__ import annotations

import dataclasses
from typing import Any

import pytest

from dcs_cbm.model import CbmField, EntityDef, FieldType
from mapping_worker import names
from mapping_worker.calibration import RULES, SIMILARITY, Calibration, Table
from mapping_worker.classify import (
    DATE_ONLY,
    DAY_OF,
    DISAGREE,
    SINGLE_COLUMN,
    Match,
    Recall,
    classify,
    date_format,
    datetime_format,
    fit,
)
from mapping_worker.facts import Column, Dataset, ForeignKey, Link, Locale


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
        (Column("d", "datetime", format="ISO 8601"), ("ISO 8601", DAY_OF)),
        (Column("d", "datetime", format="epoch_seconds"), (None, 0.0)),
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


def test_when_a_row_was_written_makes_no_child(
    make: Any, members: Dataset, entities: dict[str, EntityDef]
) -> None:
    """Nearly every database table says when a row was made and changed: a customer with a city is not an order
    placed when their row was (ADR-0155). A column that tells of something else still makes the child."""
    who = (
        Column("full_name", "text", semantic="person_name"),
        Column("email", "text", semantic="email"),
        Column("phone", "text", semantic="phone"),
        Column("city", "text"),
    )
    made = Column("created_at", "datetime", format="ISO 8601")
    changed = Column("updated_at", "datetime", format="ISO 8601")
    found = classify(make(*who, made, changed), entities)
    assert "order" not in found.children
    for child in found.children:
        assert not found.fits[child].columns & {"created_at", "updated_at"}
    assert {m.column for m in found.fits[found.target].common} >= {"created_at", "updated_at"}
    # a sheet of members still has its memberships, read without the row's own times
    sheet = dataclasses.replace(members, columns=(*members.columns, made))
    member = classify(sheet, entities)
    assert (member.target, member.children) == ("person", ("membership",))
    assert "created_at" not in member.fits["membership"].columns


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


def checkins(make: Any) -> Dataset:
    """A month of gym check-ins: the date, the member, the branch and how they got in."""
    return make(
        Column("Date", "date", format="%d/%m/%Y"),
        Column("Member ID", "text"),
        Column("Branch", "text"),
        Column("Entry", "text"),
        name="data",
    )


def near(entities: dict[str, EntityDef], **close: float) -> dict[str, float]:
    """Similarities: every entity at 0.5, the named ones closer."""
    return dict.fromkeys(entities, 0.5) | close


def test_a_timestamp_field_reads_a_date_or_a_date_and_time(make: Any, entities: dict[str, EntityDef]) -> None:
    """P2-T6b1: the check-in date is the booking's start, at DATE_ONLY: its time of day is not known."""
    found = classify(checkins(make), entities)
    booking = found.fits["booking"]
    assert Match("starts_at", "Date", DATE_ONLY) in booking.matches
    assert "Date" in booking.columns
    assert found.target == "booking"


@pytest.mark.parametrize(
    ("column", "weight"),
    [
        (Column("Start Time", "datetime", format="ISO 8601"), 1.0),
        (Column("Start Time", "datetime", format="%m/%d/%Y %I:%M %p"), 1.0),
        (Column("Start Time", "datetime", format="%d/%m/%Y %H:%M", ambiguous=True), 0.7),
        (Column("Start Time", "date", format="%d/%m/%Y"), DATE_ONLY),
        (Column("Start Time", "date", format="%d/%m/%Y", ambiguous=True), 0.7),
        (Column("Start Time", "datetime", format="epoch_milliseconds"), 0.0),  # no function reads it yet
        (Column("Start Time", "time", format="%H:%M"), 0.0),
        (Column("Start Time", "text"), 0.0),
        (Column("Start Time", "datetime"), 0.0),  # a profile without a format
    ],
)
def test_how_a_column_fits_a_timestamp(column: Column, weight: float, entities: dict[str, EntityDef]) -> None:
    starts = next(f for f in entities["booking"].fields if f.name == "starts_at")
    assert fit(starts.spec, column) == weight
    assert datetime_format(column)[1] == weight


def test_similarity_chooses_among_close_entities(make: Any, entities: dict[str, EntityDef]) -> None:
    """Name, e-mail and phone fit four entities equally: the one closest in meaning is the target."""
    data = make(Column("Name", "text"), Column("Email", "text"), Column("Phone", "text"))
    assert classify(data, entities).target == "party"  # the rules alone: dictionary order breaks the tie
    for entity in ("person", "employee"):
        found = classify(data, entities, near(entities, **{entity: 0.8}))
        assert found.target == entity
        assert found.confidence <= DISAGREE  # the rules did not pick it


def test_similarity_never_lifts_a_far_entity(make: Any, entities: dict[str, EntityDef]) -> None:
    """Check-ins name a member, and a membership is the closest in meaning: they are bookings still, but a person
    looks."""
    data = checkins(make)
    by_rules = classify(data, entities)
    assert by_rules.fits["membership"].score < 0.7 * by_rules.fits["booking"].score
    found = classify(data, entities, near(entities, membership=0.9))
    assert found.target == "booking"
    assert found.confidence == min(by_rules.confidence, DISAGREE)


def test_agreeing_signals_keep_the_confidence(members: Dataset, entities: dict[str, EntityDef]) -> None:
    by_rules = classify(members, entities)
    found = classify(members, entities, near(entities, person=0.8))
    assert (found.target, found.children, found.confidence) == (
        by_rules.target,
        by_rules.children,
        by_rules.confidence,
    )
    # a similarity for an entity the rules never matched is not a rival
    assert (
        classify(members, entities, near(entities, person=0.8, invoice=0.9)).confidence == by_rules.confidence
    )


@pytest.mark.parametrize(
    ("file", "target"),
    [(None, "party"), ("employees.csv", "employee"), ("staff_2024.xlsx", "employee"), ("leads.csv", "lead")],
)
def test_the_file_name_is_a_hint(
    make: Any, entities: dict[str, EntityDef], file: str | None, target: str
) -> None:
    """A CSV's table is ``data``: its file says what the rows are, as a sheet's name does (P2-T4d)."""
    data = make(
        Column("Name", "text"), Column("Email", "text"), Column("Phone", "text"), name="data", file=file
    )
    found = classify(data, entities)
    assert found.target == target
    assert found.fits[target].score == (3.0 if file is None else 3.5)


def test_the_confidence_is_calibrated(members: Dataset, entities: dict[str, EntityDef]) -> None:
    """With a calibration (ADR-0061), the confidence is what the raw one has meant on the corpus: the rules' table
    without the similarity, the similarity's with it. The raw confidence and the ranked candidates stay."""
    flat = Calibration(
        {RULES: Table((0.3,) * 5, ((0, 0),) * 5), SIMILARITY: Table((0.6,) * 5, ((0, 0),) * 5)}
    )
    raw = classify(members, entities)
    alone = classify(members, entities, None, flat)
    assert (alone.confidence, alone.raw_confidence) == (0.3, raw.confidence)
    assert alone.candidates == raw.candidates and alone.candidates[0] == raw.target == "person"
    assert set(alone.candidates) == set(raw.fits)
    assert classify(members, entities, near(entities, person=0.8), flat).confidence == 0.6


def test_mapping_memory_is_a_learned_synonym(members: Dataset, entities: dict[str, EntityDef]) -> None:
    """P2-T8c: a header people mapped before scores like a name. It never takes a column from a field whose name
    matches better, and the column's type must still fit the field."""
    odd = dataclasses.replace(
        members,
        columns=tuple(
            dataclasses.replace(c, name="mob_x", original_name="Mob X") if c.name == "mobile_no" else c
            for c in members.columns
        ),
    )
    plain = classify(odd, entities)
    assert "phone_e164" not in {m.field for m in plain.fits["person"].matches}
    recalled = {
        "mob_x": {("person", "phone_e164"): Recall(1.0)},
        "email": {("person", "full_name"): Recall(0.95, 3)},  # "name" names it better
        "joined": {("membership", "fee_minor"): Recall(1.0)},  # a date is no amount
    }
    found = classify(odd, entities, recalled=recalled)
    person = {m.field: m for m in found.fits["person"].matches}
    assert (person["phone_e164"].column, person["phone_e164"].recalled) == ("mob_x", 0)
    assert (person["full_name"].column, person["full_name"].recalled) == ("name", None)
    assert (person["email"].column, person["email"].recalled) == ("email", None)
    membership = {m.field: m.column for m in found.fits["membership"].matches}
    assert membership["fee_minor"] == "fee" and membership["start_date"] == "joined"
    assert found.target == "person" and person["phone_e164"].score == 1.0
    assert found.fits["person"].score == plain.fits["person"].score + 1.0
    assert classify(odd, entities, recalled={}) == plain  # nothing recalled changes nothing


def order_lines(make: Any) -> Dataset:
    data: Dataset = make(
        Column("order_id", "integer", 0, 150),
        Column("line_no", "integer", 0, 6),
        Column("qty", "integer", 0, 9),
        Column("price", "decimal", 0, 80),
        name="details",
    )
    return data


def test_a_row_that_names_its_order_is_not_an_order(make: Any, entities: dict[str, EntityDef]) -> None:
    """ADR-0193: the foreign key's column is the order's, so it is no evidence that these rows are orders; that the
    line's order is known is evidence that they are lines."""
    data = order_lines(make)
    link = Link("orders", ("order_id",), ("order",), 'trim(col("order_id"))')
    key = ForeignKey(("order_id",), "orders", ("id",))
    linked = dataclasses.replace(data, foreign=(key,), links=(link,))
    before, after = classify(data, entities), classify(linked, entities)
    assert "order_id" in {m.column for m in before.fits["order"].matches}
    assert "order" not in after.fits or "order_id" not in after.fits["order"].columns
    line = after.fits["order_line"]
    assert (after.target, line.linked, line.owned, line.lacks) == (
        "order_line",
        frozenset({"order_id"}),
        1,
        False,
    )
    assert line.score == before.fits["order_line"].score + 1.0
    # a bill's line has no bill here: no row is one, and it is no rival of what is
    assert after.fits["bill_line"].lacks and "bill_line" not in after.candidates


def test_another_tables_number_says_nothing(make: Any, entities: dict[str, EntityDef]) -> None:
    """``carrier`` holds a shipper's number: no shipment's carrier. A key in words may still be one."""
    data = make(
        Column("order_id", "integer", 0, 400, original_name="Order ID"),
        Column("carrier", "integer", 0, 3),
        Column("status", "text", 0, 4, semantic="enum"),
        name="orders",
    )
    key = ForeignKey(("carrier",), "shippers", ("shipper_id",))
    words = dataclasses.replace(
        data, columns=tuple(dataclasses.replace(c, inferred_type="text") for c in data.columns)
    )
    for found, expected in ((data, False), (words, True)):
        fit_of = classify(dataclasses.replace(found, foreign=(key,)), entities).fits["shipment"]
        assert ("carrier" in {m.column for m in fit_of.matches}) is expected


def test_nothing_that_stands_alone(make: Any, entities: dict[str, EntityDef]) -> None:
    """All that the columns speak of is a line of a record nothing names: a person says what the rows are. Without
    links there is nothing to tell by, and the lines are proposed as before."""
    data = make(Column("thing_id", "integer", 0, 9), Column("bill_line_total", "decimal", 0, 9), name="x")
    link = Link("things", ("thing_id",), ("location",), 'trim(col("thing_id"))')
    found = classify(dataclasses.replace(data, links=(link,)), entities)
    assert (found.target, found.candidates, found.confidence) == (None, (), 0.0)
    assert {e: f.lacks for e, f in found.fits.items()} == {"order_line": True, "invoice_line": True}
    assert classify(data, entities).target == "order_line"

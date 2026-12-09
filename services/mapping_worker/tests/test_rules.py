"""The rule draft: the plainest DSL expression per field type, child references, the source key and the notes."""

from __future__ import annotations

import dataclasses
from typing import Any

from dcs_cbm.model import EntityDef
from mapping_worker.classify import Recall, classify
from mapping_worker.facts import Column, Dataset, Locale
from mapping_worker.proposal import Proposal, columns_read
from mapping_worker.rules import HASHED_KEY, PROPOSER, REPEATED_KEY, UNIQUE_KEY, draft, remembered


def rule_draft(data: Dataset, entities: dict[str, EntityDef], locale: Locale) -> Proposal:
    found = draft(classify(data, entities), data, entities, locale)
    assert found is not None
    return found


def exprs(proposal: Proposal, entity: str) -> dict[str, str]:
    return {name: p.expr for name, p in proposal.fields[entity].items()}


def test_the_member_sheet(members: Dataset, entities: dict[str, EntityDef], india: Locale) -> None:
    proposal = rule_draft(members, entities, india)
    assert (proposal.proposer, proposal.target, proposal.children) == (PROPOSER, "person", ("membership",))
    assert exprs(proposal, "person") == {
        "full_name": 'trim(col("name"))',
        "email": 'email_norm(col("email"))',
        "phone_e164": 'phone_e164(col("mobile_no"), "IN")',
        "code": 'trim(col("member_id"))',
    }
    assert exprs(proposal, "membership") == {
        "person_id": "ref(person)",
        "member_code": 'trim(col("member_id"))',
        "plan_name": 'trim(col("plan"))',
        "start_date": 'parse_date(col("joined"), "%d/%m/%Y")',
        "fee_minor": 'to_minor(parse_amount(col("fee"), "en_IN"), "INR")',
        "currency": '"INR"',  # the books' currency, as the fee has none of its own
    }
    assert (proposal.source_pk, proposal.key_confidence) == ('trim(col("member_id"))', UNIQUE_KEY)
    assert (proposal.confidence, proposal.notes) == (1.0, ())
    assert len(list(proposal.entries())) == 10


def test_an_expression_for_every_field_type(make: Any, entities: dict[str, EntityDef], india: Locale) -> None:
    data = make(
        Column("Membership No", "text", 0, 400),
        Column("Plan", "text"),
        Column("Membership Status", "text"),
        Column("Currency", "text"),
        Column("Membership Fee", "text"),
        Column("Sessions", "integer"),
        Column("Auto Renew", "boolean"),
        Column("Valid From", "date", format="%d/%m/%Y", ambiguous=True),
        Column("Deleted", "boolean"),
        name="plans",
    )
    proposal = rule_draft(data, entities, india)
    assert proposal.target == "membership"
    fields = proposal.fields["membership"]
    assert {name: p.expr for name, p in fields.items()} == {
        "member_code": 'trim(col("Membership No"))',
        "plan_name": 'trim(col("Plan"))',
        "status": 'lower(trim(col("Membership Status")))',
        "currency": 'upper(trim(col("Currency")))',
        "fee_minor": 'to_minor(parse_amount(col("Membership Fee"), "en_IN"), upper(trim(col("Currency"))))',
        "sessions_included": 'cast(col("Sessions"), int)',
        "auto_renew": 'cast(col("Auto Renew"), bool)',
        "start_date": 'parse_date(col("Valid From"), "%d/%m/%Y")',
        "is_deleted": 'cast(col("Deleted"), bool)',
    }
    assert fields["fee_minor"].confidence == 0.6  # an amount kept as text
    assert fields["start_date"].confidence == 0.7  # day and month could be either way round
    assert fields["status"].confidence == 0.9  # enum values cannot be checked from the profile
    assert proposal.confidence == 0.6


def test_decimals_and_countries(make: Any, entities: dict[str, EntityDef], india: Locale) -> None:
    data = make(
        Column("City", "text"), Column("Lat", "decimal"), Column("Lng", "decimal"), Column("Country", "text")
    )
    proposal = rule_draft(data, entities, india)
    assert proposal.target == "address"
    assert exprs(proposal, "address") == {
        "city": 'trim(col("City"))',
        "latitude": 'parse_amount(col("Lat"), "en_IN")',
        "longitude": 'parse_amount(col("Lng"), "en_IN")',
        "country_code": 'upper(trim(col("Country")))',
    }


def test_amounts_are_read_with_the_decimal_mark_the_profile_found(
    make: Any, entities: dict[str, EntityDef], india: Locale
) -> None:
    """A profiled amount (ADR-0052) fits money as well as a plain number does; its decimal mark overrides the
    organisation's, and only when every value was read with it."""

    def fee(column: Column, locale: Locale) -> str:
        data = make(Column("Membership No", "text", 0, 400), Column("Plan", "text"), column, name="plans")
        return exprs(rule_draft(data, entities, locale), "membership")["fee_minor"]

    assert fee(Column("Membership Fee", "amount", format="decimal_point"), india) == (
        'to_minor(parse_amount(col("Membership Fee"), "en_IN"), "INR")'
    )
    assert fee(Column("Membership Fee", "amount", format="decimal_comma"), india) == (
        'to_minor(parse_amount(col("Membership Fee"), "de_DE"), "INR")'
    )
    germany = Locale("DE", "EUR")
    assert fee(Column("Membership Fee", "amount", format="decimal_comma"), germany) == (
        'to_minor(parse_amount(col("Membership Fee"), "de_DE"), "EUR")'
    )
    assert fee(Column("Membership Fee", "amount", format="decimal_point"), germany) == (
        'to_minor(parse_amount(col("Membership Fee"), "en_US"), "EUR")'
    )
    assert fee(Column("Membership Fee", "decimal"), germany) == (  # a plain number keeps the organisation's
        'to_minor(parse_amount(col("Membership Fee"), "de_DE"), "EUR")'
    )
    data = make(
        Column("Membership No", "text", 0, 400), Column("Membership Fee", "amount", format="decimal_point")
    )
    assert rule_draft(data, entities, india).fields["membership"]["fee_minor"].confidence == 1.0


def test_no_phone_rule_without_a_phone_region(members: Dataset, entities: dict[str, EntityDef]) -> None:
    proposal = rule_draft(members, entities, Locale("ZZ", "USD"))
    assert "phone_e164" not in proposal.fields["person"]
    assert proposal.notes == ("person.phone_e164: no rule for column 'mobile_no' in this locale",)
    assert 'parse_amount(col("fee"), "en_US")' in proposal.fields["membership"]["fee_minor"].expr


def test_no_money_rule_without_a_currency(members: Dataset, entities: dict[str, EntityDef]) -> None:
    """The business profile's currency is optional; an amount without one is left for a person."""
    proposal = rule_draft(members, entities, Locale("IN", None))
    assert "fee_minor" not in proposal.fields["membership"]
    assert "currency" not in proposal.fields["membership"]
    assert proposal.notes == ("membership.fee_minor: no rule for column 'fee' in this locale",)


def test_a_key_with_repeats(make: Any, entities: dict[str, EntityDef], india: Locale) -> None:
    data = make(Column("Member ID", "text", 0, 380), Column("Name", "text"), Column("Email", "text"))
    proposal = rule_draft(data, entities, india)
    assert (proposal.source_pk, proposal.key_confidence) == ('trim(col("Member ID"))', REPEATED_KEY)
    assert proposal.notes[-1].startswith("source key:")


def test_without_a_key_every_column_is_hashed(
    make: Any, entities: dict[str, EntityDef], india: Locale
) -> None:
    data = make(
        Column("Name", "text", 0, 400),
        Column("Email", "text"),
        Column("Customer Code", "text", 20, 380),  # key-like but not filled
        Column("Empty", "empty"),
    )
    proposal = rule_draft(data, entities, india)
    assert proposal.source_pk == 'hash_id(col("Name"), col("Email"), col("Customer Code"))'
    assert proposal.key_confidence == HASHED_KEY
    assert columns_read(proposal.source_pk) == {"Name", "Email", "Customer Code"}


def test_no_draft_without_a_target(make: Any, entities: dict[str, EntityDef], india: Locale) -> None:
    data = make(Column("zzz", "text"))
    assert draft(classify(data, entities), data, entities, india) is None


def test_columns_read() -> None:
    assert columns_read('concat(col("a"), " ", trim(col("b")))') == {"a", "b"}
    assert columns_read("ref(person)") == frozenset()
    assert columns_read("col(") == frozenset()  # does not parse
    assert columns_read("col(1)") == frozenset()  # not a column name: the checker refuses it later


def test_a_match_from_mapping_memory_says_so(
    members: Dataset, entities: dict[str, EntityDef], india: Locale
) -> None:
    """P2-T8c: the reviewer sees which fields Mapping Memory matched, and whose acceptance it was, without names."""
    odd = dataclasses.replace(
        members,
        columns=tuple(
            dataclasses.replace(c, name="mob_x", original_name="Mob X") if c.name == "mobile_no" else c
            for c in members.columns
        ),
    )
    for recall, said in (
        (Recall(1.0), "accepted before in this organisation"),
        (Recall(0.9, 4), "accepted by 4 other organisations"),
    ):
        found = classify(odd, entities, recalled={"mob_x": {("person", "phone_e164"): recall}})
        proposal = draft(found, odd, entities, india)
        assert proposal is not None
        assert proposal.fields["person"]["phone_e164"].expr == 'phone_e164(col("mob_x"), "IN")'
        assert proposal.fields["person"]["phone_e164"].confidence == recall.score
        assert f"person.phone_e164: column 'mob_x' matched from Mapping Memory: {said}" in proposal.notes
        assert remembered(recall.orgs).endswith(said)

"""A dataset a mapping template knows gets its proposal from the template (P2-T10, ADR-0067)."""

from __future__ import annotations

import dataclasses
from typing import Any

import pytest

from dcs_cbm.model import EntityDef
from dcs_cbm.templates import TEMPLATES, Template
from dcs_dsl import DslType, Literal, check, for_field
from mapping_worker.facts import Column, Dataset, Locale
from mapping_worker.proposal import Proposal
from mapping_worker.spec import decide
from mapping_worker.templated import TEMPLATE, _written, propose

TAU = 0.9


@pytest.fixture
def ctx(entities: dict[str, EntityDef], dictionary: dict[str, Any]) -> dict[str, Any]:
    return {
        "version": 1,
        "threshold": TAU,
        "tenant_id": "org_test",
        "entities": entities,
        "dictionary": dictionary,
    }


def text(name: str, rows: int = 30, distinct: int | None = None, **kw: Any) -> Column:
    return Column(name, "text", 0, rows if distinct is None else distinct, **kw)


def vouchers(make: Any, *extra: Column) -> Dataset:
    data: Dataset = make(
        text("@vchtype", distinct=4),
        text("@action", distinct=1, samples=("Create",)),
        Column("date", "integer", 0, 25, samples=("20240412", "20240419")),
        text("guid"),
        text("narration", distinct=28),
        text("vouchertypename", distinct=4, samples=("Receipt", "Purchase", "Sales")),
        Column("vouchernumber", "integer", 0, 30),
        text("partyledgername", distinct=12),
        *extra,
        name="vouchers",
        rows=30,
    )
    return dataclasses.replace(data, parser="tally")


def ledger_entries(make: Any) -> Dataset:
    data: Dataset = make(
        Column("_parent_row", "integer", 0, 30),
        text("_list", rows=60, distinct=1),
        text("ledgername", rows=60, distinct=14),
        text("isdeemedpositive", rows=60, distinct=2, samples=("No", "Yes")),
        Column("amount", "decimal", 0, 55, samples=("918653.00", "-918653.00")),
        name="vouchers / ledger entries",
        rows=60,
    )
    return dataclasses.replace(data, parser="tally")


def invoices(make: Any, issued: Column | None = None) -> Dataset:
    data: Dataset = make(
        text("Invoice No"),
        text("Client", distinct=20),
        issued or Column("Issue Date", "date", 0, 28, format="%d/%m/%Y"),
        Column("Due Date", "date", 0, 28, format="%d/%m/%Y"),
        text("Currency", distinct=2, samples=("GBP", "USD")),
        Column("Net", "amount", 0, 30, format="decimal_point"),
        text("VAT Rate", distinct=2),
        Column("VAT", "amount", 0, 25, format="decimal_point"),
        Column("Gross", "amount", 0, 30, format="decimal_point"),
        text("Status", distinct=3, samples=("Paid", "Sent", "Overdue")),
        name="invoices_2025",
        rows=30,
    )
    return data


def exprs(proposal: Proposal, entity: str) -> dict[str, str]:
    return {name: f.expr for name, f in proposal.fields[entity].items()}


def test_tally_vouchers(
    make: Any, entities: dict[str, EntityDef], india: Locale, ctx: dict[str, Any]
) -> None:
    data = vouchers(make)
    proposal = propose(data, entities, india)
    assert proposal is not None
    assert (proposal.proposer, proposal.target, proposal.children) == (
        "template:tally_vouchers@1",
        "journal_entry",
        (),
    )
    assert proposal.source_pk == 'trim(col("guid"))'
    assert exprs(proposal, "journal_entry") == {
        "number": 'trim(col("vouchernumber"))',
        "voucher_type": 'trim(col("vouchertypename"))',
        "narration": 'trim(col("narration"))',
        "entry_date": 'parse_date(col("date"), "%Y%m%d")',
    }
    assert proposal.row_filters == ('regex_match(col("@action"), "(?i)^\\\\s*delete\\\\s*$")',)
    assert proposal.confidence == TEMPLATE
    assert proposal.notes[0] == "matched template tally_vouchers@1: Tally day book: vouchers"
    decision = decide(proposal, data, **ctx)
    assert decision is not None and (decision.status, decision.problems) == ("AUTO_ACCEPTED", ())
    assert decision.document["provenance"] == {"proposer": "template:tally_vouchers@1"}
    assert decision.document["row_filters"] == [{"exclude": proposal.row_filters[0]}]


def test_cancelled_and_optional_vouchers_are_left_out(
    make: Any, entities: dict[str, EntityDef], india: Locale
) -> None:
    data = vouchers(make, text("iscancelled", distinct=2), text("isoptional", distinct=2))
    proposal = propose(data, entities, india)
    assert proposal is not None
    assert proposal.row_filters[1:] == (
        'regex_match(col("iscancelled"), "(?i)^\\\\s*yes\\\\s*$")',
        'regex_match(col("isoptional"), "(?i)^\\\\s*yes\\\\s*$")',
    )


def test_the_same_columns_from_another_parser_are_left_to_the_rules(
    make: Any, entities: dict[str, EntityDef], india: Locale
) -> None:
    assert propose(dataclasses.replace(vouchers(make), parser="structured"), entities, india) is None
    assert propose(dataclasses.replace(vouchers(make), parser=None), entities, india) is None


def test_tally_ledger_entries(
    make: Any, entities: dict[str, EntityDef], india: Locale, ctx: dict[str, Any]
) -> None:
    data = ledger_entries(make)
    proposal = propose(data, entities, india)
    assert proposal is not None
    unsigned = 'parse_amount(regex_replace(col("amount"), "^\\\\s*-", ""), "en_IN")'
    yes = 'regex_match(col("isdeemedpositive"), "(?i)^\\\\s*yes\\\\s*$")'
    assert exprs(proposal, "journal_line") == {
        "debit_minor": f'to_minor(if_({yes}, {unsigned}, cast(lit(0), decimal)), "INR")',
        "credit_minor": f'to_minor(if_({yes}, cast(lit(0), decimal), {unsigned}), "INR")',
        "currency": '"INR"',
    }
    assert proposal.source_pk.startswith("hash_id(")  # nothing tells a voucher's lines apart
    assert "source key: no filled, unique key-like column; check how rows are told apart" in proposal.notes
    decision = decide(proposal, data, **ctx)
    assert decision is not None and decision.status == "DRAFT" and not decision.problems


def test_without_the_books_currency_the_amounts_are_left_out(
    make: Any, entities: dict[str, EntityDef]
) -> None:
    proposal = propose(ledger_entries(make), entities, Locale("IN", None))
    assert proposal is not None
    assert exprs(proposal, "journal_line") == {}
    assert "journal_line.debit_minor: left out, as the books have no currency" in proposal.notes


def test_an_invoice_register(
    make: Any, entities: dict[str, EntityDef], india: Locale, ctx: dict[str, Any]
) -> None:
    data = invoices(make)
    proposal = propose(data, entities, india)
    assert proposal is not None
    currency = 'upper(trim(col("Currency")))'
    assert exprs(proposal, "invoice") == {
        "number": 'trim(col("Invoice No"))',
        "issued_on": 'parse_date(col("Issue Date"), "%d/%m/%Y")',
        "due_on": 'parse_date(col("Due Date"), "%d/%m/%Y")',
        "status": 'lower(trim(col("Status")))',
        "currency": currency,
        "subtotal_minor": f'to_minor(parse_amount(col("Net"), "en_IN"), {currency})',
        "tax_minor": f'to_minor(parse_amount(col("VAT"), "en_IN"), {currency})',
        "total_minor": f'to_minor(parse_amount(col("Gross"), "en_IN"), {currency})',
    }
    assert proposal.source_pk == 'trim(col("Invoice No"))' and proposal.key_confidence == TEMPLATE
    decision = decide(proposal, data, **ctx)
    # status and currency are read from text, which fits them at 0.9: still tau_auto
    assert decision is not None and (decision.status, decision.confidence) == ("AUTO_ACCEPTED", 0.9)


def test_a_register_from_a_database_is_keyed_as_its_table_is(
    make: Any, entities: dict[str, EntityDef], india: Locale
) -> None:
    """A template any export may match reads the key off a header; one of a known system keeps its own."""
    data = invoices(make)
    table = dataclasses.replace(data, columns=(*data.columns, Column("id", "integer", 0, 30)), key=("id",))
    proposal = propose(table, entities, india)
    assert proposal is not None
    assert (proposal.source_pk, proposal.key_confidence) == ('trim(col("id"))', 1.0)
    tally = propose(dataclasses.replace(vouchers(make), key=("Date",)), entities, india)
    unkeyed = propose(vouchers(make), entities, india)
    assert tally is not None and unkeyed is not None and tally.source_pk == unkeyed.source_pk


def test_a_date_that_reads_both_ways_goes_to_a_person(
    make: Any, entities: dict[str, EntityDef], india: Locale, ctx: dict[str, Any]
) -> None:
    issued = Column("Issue Date", "date", 0, 28, format="%d/%m/%Y", ambiguous=True)
    proposal = propose(invoices(make, issued), entities, india)
    assert proposal is not None and proposal.fields["invoice"]["issued_on"].confidence == 0.7
    decision = decide(proposal, invoices(make, issued), **ctx)
    assert decision is not None and decision.status == "DRAFT"


def test_a_column_that_cannot_fill_its_field_is_left_out(
    make: Any, entities: dict[str, EntityDef], india: Locale
) -> None:
    data = invoices(make)
    data = dataclasses.replace(
        data,
        columns=tuple(Column("Due Date", "text", 0, 28) if c.name == "Due Date" else c for c in data.columns),
    )
    proposal = propose(data, entities, india)
    assert proposal is not None and "due_on" not in proposal.fields["invoice"]
    assert (
        "invoice.due_on: column 'Due Date' does not hold what the template expects; left out"
        in proposal.notes
    )


def test_a_template_that_cannot_fill_its_target_leaves_it_to_the_rules(
    make: Any, entities: dict[str, EntityDef], india: Locale
) -> None:
    assert propose(invoices(make, Column("Issue Date", "text", 0, 28)), entities, india) is None


def test_a_customer_list(
    make: Any, entities: dict[str, EntityDef], india: Locale, ctx: dict[str, Any]
) -> None:
    data = make(
        text("Customer Name"),
        text("Email", semantic="email"),
        text("Phone", semantic="phone"),
        text("GSTIN", semantic="gstin"),
        text("Address"),
        text("City", distinct=8),
        name="customers",
        rows=30,
    )
    proposal = propose(data, entities, india)
    assert proposal is not None
    assert (proposal.target, proposal.children) == ("party", ("address", "identifier"))
    assert exprs(proposal, "party") == {
        "name": 'trim(col("Customer Name"))',
        "email": 'email_norm(col("Email"))',
        "phone_e164": 'phone_e164(col("Phone"), "IN")',
    }
    assert exprs(proposal, "address") == {
        "party_id": "ref(party)",
        "full_address": 'trim(col("Address"))',
        "city": 'trim(col("City"))',
    }
    assert exprs(proposal, "identifier") == {
        "party_id": "ref(party)",
        "scheme": '"gstin"',
        "value": 'gstin_norm(col("GSTIN"))',
    }
    assert proposal.source_pk == 'trim(col("Customer Name"))'
    decision = decide(proposal, data, **ctx)
    assert decision is not None
    assert (decision.status, decision.problems) == ("AUTO_ACCEPTED", ())


def test_a_child_needs_a_column_of_its_own(make: Any, entities: dict[str, EntityDef], india: Locale) -> None:
    data = make(
        text("Client"), text("Email", semantic="email"), text("Country", distinct=3), name="clients", rows=30
    )
    proposal = propose(data, entities, india)
    assert proposal is not None and proposal.children == ()  # the country alone makes no address
    assert "country_code" in proposal.fields["party"]


def test_no_template_no_proposal(members: Dataset, entities: dict[str, EntityDef], india: Locale) -> None:
    assert propose(members, entities, india) is None


@pytest.mark.parametrize("template", TEMPLATES, ids=lambda t: t.id)
def test_every_template_expression_type_checks(template: Template, entities: dict[str, EntityDef]) -> None:
    columns = {r.name: r.name for r in template.roles}
    types = {r.name: DslType.TEXT for r in template.roles}  # Bronze holds text
    for entity, values in template.fields.items():
        specs = {f.name: f.spec for f in entities[entity].fields}
        for name, value in values.items():
            if isinstance(value, str):
                continue
            expr = _written(value, columns, Literal("INR"))
            assert expr is not None, f"{entity}.{name}"
            check(expr, types, target=for_field(specs[name].type))
    for dsl in template.row_filters:
        expr = _written(dsl, columns, None)
        assert expr is not None
        check(expr, types, target=DslType.BOOL)

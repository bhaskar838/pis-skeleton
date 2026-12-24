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
    booked = 'split_part(col("amount"), "=", -1)'
    unsigned = f'parse_amount(regex_replace({booked}, "^\\\\s*-", ""), "en_IN")'
    debit = f'regex_match({booked}, "^\\\\s*-")'
    assert exprs(proposal, "journal_line") == {
        "debit_minor": f'to_minor(if_({debit}, {unsigned}, cast(lit(0), decimal)), "INR")',
        "credit_minor": f'to_minor(if_({debit}, cast(lit(0), decimal), {unsigned}), "INR")',
        "currency": '"INR"',
    }
    assert proposal.source_pk.startswith("hash_id(")  # nothing tells a voucher's lines apart
    assert "source key: no filled, unique key-like column; check how rows are told apart" in proposal.notes
    decision = decide(proposal, data, **ctx)
    assert decision is not None and decision.status == "DRAFT" and not decision.problems


def keyed(data: Dataset, *extra: Column) -> Dataset:
    """The table as a read over the Bridge brings it: with the key the parser gives its rows."""
    columns = (*data.columns, *extra, Column("_key", "text", 0, data.row_count))
    return dataclasses.replace(data, columns=columns, key=("_key",))


def ledgers(make: Any, *extra: Column) -> Dataset:
    data: Dataset = make(
        text("@name"),
        text("parent", distinct=9),
        Column("openingbalance", "decimal", 3, 25),
        text("partygstin", distinct=14),
        text("ledstatename", distinct=3),
        *extra,
        name="ledgers",
        rows=30,
    )
    return dataclasses.replace(data, parser="tally")


def test_a_line_read_over_the_bridge_is_accepted_by_its_key(
    make: Any, entities: dict[str, EntityDef], india: Locale, ctx: dict[str, Any]
) -> None:
    data = keyed(ledger_entries(make))
    proposal = propose(data, entities, india)
    assert proposal is not None and proposal.source_pk == 'trim(col("_key"))'
    decision = decide(proposal, data, **ctx)
    assert decision is not None and (decision.status, decision.problems) == ("AUTO_ACCEPTED", ())


def test_a_key_the_source_vouches_for_needs_no_count(
    make: Any, entities: dict[str, EntityDef], india: Locale
) -> None:
    """The profile's estimate may count 28 GUIDs of 30."""
    data = vouchers(make)
    counted = dataclasses.replace(
        data,
        columns=tuple(
            dataclasses.replace(c, distinct_count=28) if c.name == "guid" else c for c in data.columns
        ),
    )
    assert propose(counted, entities, india) is None
    proposal = propose(keyed(counted), entities, india)
    assert proposal is not None and proposal.source_pk == 'trim(col("guid"))'
    missing = tuple(dataclasses.replace(c, null_count=1) if c.name == "guid" else c for c in counted.columns)
    assert propose(keyed(dataclasses.replace(counted, columns=missing)), entities, india) is None
    # a register any export may match must still be one row per invoice
    register = invoices(make)
    repeated = tuple(
        dataclasses.replace(c, distinct_count=20) if c.name == "Invoice No" else c for c in register.columns
    )
    assert propose(keyed(dataclasses.replace(register, columns=repeated)), entities, india) is None


def test_a_debtors_ledger_is_also_a_party(
    make: Any, entities: dict[str, EntityDef], india: Locale, ctx: dict[str, Any]
) -> None:
    data = keyed(ledgers(make), text("_group", distinct=6))
    proposal = propose(data, entities, india)
    assert proposal is not None
    assert proposal.proposer == "template:tally_ledgers@1" and proposal.source_pk == 'trim(col("_key"))'
    assert (proposal.target, proposal.children) == ("ledger_account", ("party", "address", "identifier"))
    held = 'regex_match(col("_group"), "(?i)^\\\\s*sundry (debtors|creditors)\\\\s*$")'
    party = exprs(proposal, "party")
    assert party["name"] == f'if_({held}, trim(col("@name")), null)'
    assert party["type"].startswith(f'if_({held}, map_values(col("_group"), {{"Sundry Debtors": "b2b"')
    # its address and GSTIN are the party's, in the rows that have one
    assert exprs(proposal, "address")["party_id"] == "ref(party)"
    assert exprs(proposal, "identifier") == {
        "party_id": "ref(party)",
        "scheme": '"gstin"',
        "value": f'if_({held}, gstin_norm(col("partygstin")), null)',
    }
    decision = decide(proposal, data, **ctx)
    assert decision is not None and (decision.status, decision.problems) == ("AUTO_ACCEPTED", ())


def test_an_exported_list_of_ledgers_goes_by_the_group_it_names(
    make: Any, entities: dict[str, EntityDef], india: Locale, ctx: dict[str, Any]
) -> None:
    data = ledgers(make)
    proposal = propose(data, entities, india)
    assert proposal is not None and proposal.proposer == "template:tally_ledger_list@1"
    assert proposal.source_pk == 'trim(col("@name"))'
    assert "is_bank" not in proposal.fields["ledger_account"]  # a group of the business's own may be a bank's
    assert exprs(proposal, "party")["name"].startswith('if_(regex_match(col("parent"), ')
    decision = decide(proposal, data, **ctx)
    assert decision is not None and (decision.status, decision.problems) == ("AUTO_ACCEPTED", ())


def test_without_an_address_or_a_gstin_there_is_only_the_party(
    make: Any, entities: dict[str, EntityDef], india: Locale
) -> None:
    data = ledgers(make)
    bare = tuple(c for c in data.columns if c.name not in ("partygstin", "ledstatename"))
    proposal = propose(dataclasses.replace(data, columns=bare), entities, india)
    assert proposal is not None and proposal.children == ("party",)


def test_a_stock_item_is_a_product_and_an_inventory_item(
    make: Any, entities: dict[str, EntityDef], india: Locale, ctx: dict[str, Any]
) -> None:
    items = make(
        text("@name"), text("parent", distinct=4), text("baseunits", distinct=2), name="stock items", rows=30
    )
    data = keyed(dataclasses.replace(items, parser="tally"))
    proposal = propose(data, entities, india)
    assert proposal is not None and (proposal.target, proposal.children) == ("product", ("inventory_item",))
    item = exprs(proposal, "inventory_item")
    assert (item["product_id"], item["name"]) == ("ref(product)", 'trim(col("@name"))')
    decision = decide(proposal, data, **ctx)
    assert decision is not None and (decision.status, decision.problems) == ("AUTO_ACCEPTED", ())


def test_a_cost_centre_and_nobody_on_the_payroll(
    make: Any, entities: dict[str, EntityDef], india: Locale, ctx: dict[str, Any]
) -> None:
    centres = make(
        text("@name"),
        text("parent", distinct=4),
        text("category", distinct=2),
        text("forpayroll", distinct=2, samples=("No", "Yes")),
        name="cost centres",
        rows=30,
    )
    data = keyed(dataclasses.replace(centres, parser="tally"))
    proposal = propose(data, entities, india)
    assert proposal is not None and (proposal.target, proposal.children) == ("cost_centre", ())
    centre = exprs(proposal, "cost_centre")
    assert centre["name"] == 'trim(col("@name"))' and set(centre) == {"name", "parent_name", "category"}
    decision = decide(proposal, data, **ctx)
    assert decision is not None and (decision.status, decision.problems) == ("AUTO_ACCEPTED", ())
    assert [f for f in decision.document["row_filters"] if "forpayroll" in f["exclude"]]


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
    for dsl in (*template.row_filters, *(d for d in template.when.values() if d is not None)):
        expr = _written(dsl, columns, None)
        assert expr is not None
        check(expr, types, target=DslType.BOOL)

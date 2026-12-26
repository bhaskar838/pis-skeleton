"""The rule draft: the plainest DSL expression per field type, child references, the source key and the notes."""

from __future__ import annotations

import dataclasses
from typing import Any

import duckdb
import pytest

from dcs_cbm.model import EntityDef
from dcs_dsl import compile_expr, install, unparse
from dcs_dsl.formats import TIME_ZONES
from dcs_dsl.sql import DUCKDB
from dcs_dsl.types import DslType
from mapping_worker.classify import DATE_ONLY, DAY_OF, Recall, classify
from mapping_worker.facts import COUNTRY_ZONES, Column, Dataset, ForeignKey, Link, Locale
from mapping_worker.proposal import UNPIVOTED, Proposal, call, col, columns_read
from mapping_worker.rules import (
    HASHED_KEY,
    NO_ZONE,
    PROPOSER,
    REPEATED_KEY,
    TOTAL_LABEL,
    TOTAL_TEXT,
    UNIQUE_KEY,
    draft,
    remembered,
    row_filters,
)
from mapping_worker.wide import unpivoted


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


def test_the_key_the_source_declares_goes_before_any_guess(
    make: Any, entities: dict[str, EntityDef], india: Locale
) -> None:
    """A database's primary key, an API's record key (ADR-0155): no header or count says it better."""
    data = make(
        Column("Member ID", "text", 0, 400),  # what the headers and the counts would choose
        Column("Name", "text", 0, 400),
        Column("Email", "text"),
        Column("branch", "integer", 0, 3),
        Column("no", "integer", 0, 150),
    )
    assert rule_draft(data, entities, india).source_pk == 'trim(col("Member ID"))'
    one = rule_draft(dataclasses.replace(data, key=("no",)), entities, india)
    assert (one.source_pk, one.key_confidence) == ('trim(col("no"))', UNIQUE_KEY)
    two = rule_draft(dataclasses.replace(data, key=("branch", "no")), entities, india)
    assert (two.source_pk, two.key_confidence) == ('hash_id(col("branch"), col("no"))', UNIQUE_KEY)
    assert not any(n.startswith("source key:") for n in two.notes)
    lacking = dataclasses.replace(data, key=("branch", "gone"))  # not all of it: no key
    assert not lacking.key_held and rule_draft(lacking, entities, india).source_pk == 'trim(col("Member ID"))'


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


def payments(make: Any, paid: Column) -> Dataset:
    return make(
        Column("Payment ID", "text", 0, 400),
        paid,
        Column("Amount", "amount", format="decimal_point"),
        name="payments",
    )


@pytest.mark.parametrize(
    ("paid", "expr", "confidence"),
    [
        (
            Column("Payment Date", "datetime", format="ISO 8601"),
            'parse_datetime(col("Payment Date"), "ISO 8601", "Asia/Kolkata")',
            1.0,
        ),
        (
            Column("Payment Date", "datetime", format="%d/%m/%Y %H:%M:%S", ambiguous=True),
            'parse_datetime(col("Payment Date"), "%d/%m/%Y %H:%M:%S", "Asia/Kolkata")',
            0.7,
        ),
        (  # a date: the time of day is not known, so it is read as midnight in the organisation's zone
            Column("Payment Date", "date", format="%d-%m-%Y"),
            'parse_datetime(col("Payment Date"), "%d-%m-%Y", "Asia/Kolkata")',
            DATE_ONLY,
        ),
    ],
)
def test_a_timestamp_is_read_with_parse_datetime(
    paid: Column, expr: str, confidence: float, make: Any, entities: dict[str, EntityDef], india: Locale
) -> None:
    """P2-T6b1: the profiled format, in the organisation's time zone."""
    proposal = rule_draft(payments(make, paid), entities, india)
    assert proposal.target == "payment"
    found = proposal.fields["payment"]["paid_at"]
    assert (found.expr, found.confidence) == (expr, confidence)


def test_a_country_with_several_time_zones(make: Any, entities: dict[str, EntityDef]) -> None:
    """No zone to read times in: UTC, at most NO_ZONE, and a note for the reviewer."""
    data = payments(make, Column("Payment Date", "datetime", format="ISO 8601"))
    proposal = rule_draft(data, entities, Locale("US", "USD"))
    found = proposal.fields["payment"]["paid_at"]
    assert (found.expr, found.confidence) == ('parse_datetime(col("Payment Date"), "ISO 8601")', NO_ZONE)
    assert (
        "payment.paid_at: times without an offset are read as UTC, as the organisation's country has more than "
        "one time zone" in proposal.notes
    )


@pytest.mark.parametrize(
    ("country", "expr", "confidence"),
    [
        (
            "IN",
            'local_date(parse_datetime(col("Invoice Date"), "ISO 8601", "Asia/Kolkata"), "Asia/Kolkata")',
            DAY_OF,
        ),
        ("US", 'local_date(parse_datetime(col("Invoice Date"), "ISO 8601"), "UTC")', NO_ZONE),
    ],
)
def test_a_date_kept_with_a_time_is_its_day(
    country: str, expr: str, confidence: float, make: Any, entities: dict[str, EntityDef]
) -> None:
    """P5-T5c: Access has no other kind of date."""
    data = make(
        Column("Invoice Number", "text", 0, 400),
        Column("Invoice Date", "datetime", format="ISO 8601"),
        Column("Status", "text"),
        name="invoices",
    )
    proposal = rule_draft(data, entities, Locale(country, "INR"))
    found = proposal.fields["invoice"]["issued_on"]
    assert (proposal.target, found.expr, found.confidence) == ("invoice", expr, confidence)
    assert any(n.startswith("invoice.issued_on: times without an offset") for n in proposal.notes) == (
        country == "US"
    )


def test_a_child_its_rows_cannot_fill_is_not_created(
    make: Any, entities: dict[str, EntityDef], india: Locale
) -> None:
    """P2-T6b1: a narration makes the payment's bank transaction a child, but no column has its posting date."""
    data = make(
        *payments(make, Column("Payment Date", "datetime", format="ISO 8601")).columns,
        Column("Narration", "text"),
        name="payments",
    )
    found = classify(data, entities)
    assert "bank_transaction" in found.children
    proposal = draft(found, data, entities, india)
    assert proposal is not None
    assert "bank_transaction" not in proposal.children and "bank_transaction" not in proposal.fields
    assert "bank_transaction: not created, as no column fills its required posted_on" in proposal.notes


def test_epochs_have_no_rule_yet(make: Any, entities: dict[str, EntityDef], india: Locale) -> None:
    data = payments(make, Column("Payment Date", "datetime", format="epoch_seconds"))
    assert "paid_at" not in rule_draft(data, entities, india).fields["payment"]


def test_every_country_zone_is_one_parse_datetime_reads() -> None:
    assert set(COUNTRY_ZONES.values()) <= set(TIME_ZONES)
    assert Locale("in", "INR").time_zone == "Asia/Kolkata"
    assert Locale("AU", "AUD").time_zone is None


def sales(make: Any, *columns: Column) -> Dataset:
    return make(
        Column("Invoice No", "text", 2, 398),
        Column("Customer", "text"),
        Column("Invoice Date", "date", format="%d/%m/%Y"),
        Column("Amount", "amount", format="decimal_point"),
        *columns,
        name="sales register",
    )


def test_subtotal_rows_are_left_out(make: Any, entities: dict[str, EntityDef], india: Locale) -> None:
    """P2-T6b1: a text column whose most frequent values include a total's label gets a row filter."""
    data = sales(
        make,
        Column("Particulars", "text", samples=("Sales", "Sub Total", "Grand Total:")),
        Column("Notes", "text", samples=("Total Gym", "Totals", "net total")),  # more than a label
        Column("Count", "integer", samples=("Total",)),  # not text
    )
    proposal = rule_draft(data, entities, india)
    exclude = unparse(call("regex_match", col("Particulars"), TOTAL_LABEL))
    assert proposal.row_filters == (exclude,)
    assert exclude == (  # a backslash is written twice in the DSL's text
        r'regex_match(col("Particulars"), "(?i)^\\s*(grand\\s*total|sub\\s*-?\\s*total|total)\\s*:?\\s*$")'
    )
    assert (
        "row filter: rows whose 'Particulars' is only a total's label are left out (subtotals)"
        in proposal.notes
    )
    assert rule_draft(sales(make), entities, india).row_filters == ()


LABELS = (
    "Total",
    " Grand Total ",
    "Sub-Total:",
    "subtotal",
    "SUB TOTAL",
    "grand  total",
    "Total\u00a0",  # a no-break space, as spreadsheets write
    "Total Gym",
    "Totals",
    "Net total",
    "Sub-Sub-Total",
    "",
)


def test_python_reads_a_total_label_as_the_filter_does() -> None:
    """The worker reads the profile's values in Python; the load runs the filter in DuckDB: they agree."""
    compiled = compile_expr(unparse(call("regex_match", col("v"), TOTAL_LABEL)), DUCKDB, {"v": DslType.TEXT})
    con = duckdb.connect()
    for statement in install(DUCKDB):
        con.execute(statement)
    value = f"${len(compiled.params) + 1}"
    sql = f'SELECT {compiled.sql} FROM (SELECT CAST({value} AS VARCHAR) AS "v") AS t'
    for label in LABELS:
        row = con.execute(sql, [*compiled.params, label]).fetchone()
        assert row is not None
        assert bool(row[0]) == bool(TOTAL_TEXT.match(label)), label
    assert [label for label in LABELS if TOTAL_TEXT.match(label)] == list(LABELS[:7])


def test_at_most_twenty_filters(make: Any) -> None:
    data = make(*(Column(f"c{i}", "text", samples=("Total",)) for i in range(25)))
    assert len(row_filters(data)) == 20


def branch_sales(make: Any) -> Dataset:
    """Sales per branch, a column per month (P2-T6b2)."""
    return make(
        Column("Branch Code", "text", 0, 12),
        Column("Branch", "text", 0, 12),
        *(Column(m, "amount", 0, 12, format="decimal_point") for m in ("Apr-24", "May-24", "Jun-24")),
        name="sales by branch",
        rows=12,
    )


def test_an_unpivoted_sheet(make: Any, entities: dict[str, EntityDef], india: Locale) -> None:
    """The draft reads the long view: the period's header with its day added, a key per row and period."""
    data = branch_sales(make)
    long = unpivoted(data)
    assert long is not None and long.unpivot is not None
    proposal = rule_draft(long, entities, india)
    assert proposal.unpivot == long.unpivot
    read = [p.expr for _, _, p in proposal.entries() if "Date" in columns_read(p.expr)]
    assert read == ['parse_date(concat("1 ", trim(col("Date"))), "%d %b-%y")']
    # the branch code is unique among the sheet's 12 rows, though not among the 36 the unpivot makes
    assert (proposal.source_pk, proposal.key_confidence) == (
        'concat(trim(col("Branch Code")), "|", trim(col("Date")))',
        UNIQUE_KEY,
    )
    assert (
        "unpivot: 3 columns named like periods ('Apr-24' to 'Jun-24') become rows, 'Date' holding each one's "
        "header and 'Amount' its cell; check what the cells are" in proposal.notes
    )
    assert proposal.confidence <= UNPIVOTED < 0.9


def test_an_unpivot_without_a_key_column(make: Any, entities: dict[str, EntityDef], india: Locale) -> None:
    data = make(
        Column("Campaign", "text", 0, 12),
        *(Column(m, "integer", 0, 12) for m in ("2024-04", "2024-05", "2024-06")),
        rows=12,
    )
    long = unpivoted(data)
    assert long is not None
    proposal = rule_draft(long, entities, india)
    assert proposal.source_pk == 'concat(hash_id(col("Campaign")), "|", trim(col("Date")))'
    assert proposal.key_confidence == HASHED_KEY


def test_a_row_names_its_parents(make: Any, entities: dict[str, EntityDef], india: Locale) -> None:
    """P2-T14: a text column that names one of the target's references (by the reference's synonyms: an expense's
    claimant is an employee, its merchant a party) is that entity's name, one per row, and the reference is a ref."""
    data = make(
        Column("Date", "date", format="%Y-%m-%d"),
        Column("Employee", "text", 0, 3),
        Column("Merchant", "text", 0, 40),
        Column("Category", "text", 0, 6, semantic="enum"),
        Column("Amount", "decimal"),
        name="expenses",
    )
    proposal = rule_draft(data, entities, india)
    assert proposal.target == "expense"
    assert {"employee", "party"} <= set(proposal.children)
    assert exprs(proposal, "employee") == {"full_name": 'trim(col("Employee"))'}
    assert exprs(proposal, "party") == {"name": 'trim(col("Merchant"))'}
    assert exprs(proposal, "expense")["employee_id"] == "ref(employee)"
    assert exprs(proposal, "expense")["party_id"] == "ref(party)"
    assert any(n.startswith("party: one per row, its name from column 'Merchant'") for n in proposal.notes)


def test_a_column_a_field_reads_names_no_parent(
    make: Any, entities: dict[str, EntityDef], india: Locale
) -> None:
    """A bank line's payee is its counterparty field: the same column does not also make a party."""
    data = make(
        Column("Date", "date", format="%Y-%m-%d"),
        Column("Payee", "text", 0, 40),
        Column("Amount", "decimal"),
        Column("Narration", "text"),
        name="bank statement",
    )
    proposal = rule_draft(data, entities, india)
    assert proposal.target == "bank_transaction"
    assert exprs(proposal, "bank_transaction")["counterparty"] == 'trim(col("Payee"))'
    assert "party" not in proposal.fields


def test_a_row_that_names_another_tables_record(
    make: Any, entities: dict[str, EntityDef], india: Locale
) -> None:
    """ADR-0193: the source's foreign keys go before a name in the row: no party is made of a customer's number, nor
    of the name beside it."""
    data = dataclasses.replace(
        make(
            Column("order_no", "text", 0, 400),
            Column("customer", "text", 0, 90),
            Column("customer_name", "text", 0, 90),
            Column("ordered_at", "datetime", format="ISO 8601"),
            Column("total", "decimal"),
            name="orders",
        ),
        foreign=(ForeignKey(("customer",), "customers", ("code",)),),
    )
    unlinked = rule_draft(data, entities, india)  # the customers have no mapping yet
    assert unlinked.target == "order"
    assert exprs(unlinked, "party") == {"name": 'trim(col("customer_name"))'}  # never the key
    link = Link("customers", ("customer",), ("party",), 'trim(col("customer"))')
    linked = rule_draft(dataclasses.replace(data, links=(link,)), entities, india)
    assert exprs(linked, "order")["party_id"] == 'ref_of(party, "customers", trim(col("customer")))'
    assert "party" not in linked.fields
    assert (
        "order.party_id: the row of 'customers' that 'customer' names, by the source's foreign key"
        in linked.notes
    )

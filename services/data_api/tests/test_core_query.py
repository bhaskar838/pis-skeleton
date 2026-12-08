"""The Model explorer's reading of core, without a database (P2-T13a, ADR-0051): what each entity returns, the
filters it accepts and the SQL they become."""

from __future__ import annotations

import datetime as dt
import decimal
import uuid
from typing import Any

import pytest

from data_api import core_query as cq
from dcs_cbm.entities import CBM
from dcs_cbm.model import EntityDef


def entity(name: str) -> EntityDef:
    e = cq.entity(name)
    assert e is not None
    return e


def present(e: EntityDef) -> set[str]:
    return {c.name for c in e.columns}


def parse(name: str, *raw: str, columns: set[str] | None = None) -> list[cq.Filter]:
    e = entity(name)
    return cq.parse_filters(e, raw, present(e) if columns is None else columns)


TEXT_OPS = "use one of the operators eq, ne, contains, null, not_null (field:operator:value)."


def refused(name: str, raw: str) -> str:
    with pytest.raises(cq.FilterError) as caught:
        parse(name, raw)
    return str(caught.value)


def test_every_cbm_entity_is_known_and_nothing_else() -> None:
    assert cq.tables() == list(CBM.tables)
    assert all(cq.entity(t) is not None for t in CBM.tables)
    assert cq.entity("pg_authid") is None and cq.entity("person; DROP TABLE x") is None


def test_the_values_are_business_columns_without_encrypted_ones() -> None:
    columns = {c.name: c for c in cq.api_columns(entity("membership"))}
    assert "id" not in columns and "source_refs" not in columns and "valid_from" not in columns
    fee, base, fx = columns["fee_minor"], columns["fee_base_minor"], columns["fx_rate_to_base"]
    assert (fee.type, fee.derived, fee.ops) == ("money", False, cq.ORDERED)
    assert (base.type, base.derived, base.ops, base.field) == ("money", True, (), "fee_minor")
    assert (fx.type, fx.derived, fx.field) == ("decimal", True, "currency")
    person = {c.name: c for c in cq.api_columns(entity("person"))}
    assert person["party_id"].ref == "party" and person["party_id"].ops == cq.EQUALITY
    assert person["gender"].values == ("female", "male", "other", "undisclosed")
    assert person["full_name"].pii == "pii" and person["full_name"].ops == cq.TEXTUAL
    [hint] = [c for c in cq.api_columns(entity("identifier")) if c.field == "secret_value"]
    assert (hint.name, hint.type, hint.derived, hint.pii, hint.ops) == (
        "secret_value_hint",
        "text",
        True,
        "pii",
        (),
    )


def test_columns_the_tenant_does_not_have_yet_are_left_out() -> None:
    e = entity("person")
    assert [c.name for c in cq.api_columns(e, {"id", "full_name", "email"})] == ["full_name", "email"]
    with pytest.raises(cq.FilterError, match="'job_title' is not a field of person"):
        cq.parse_filters(e, ["job_title:eq:CEO"], {"id", "full_name"})


def test_live_rows_are_current_and_not_deleted() -> None:
    e = entity("person")
    assert cq.live(e) == "is_current AND NOT is_deleted"
    assert cq.live(e, include_deleted=True) == "is_current"


@pytest.mark.parametrize(
    ("raw", "value"),
    [
        ("full_name:contains:Asha", "Asha"),
        ("gender:eq:female", "female"),
        ("marketing_opt_in:eq:false", False),
        ("date_of_birth:lt:1990-01-31", dt.date(1990, 1, 31)),
        (
            "party_id:eq:00000000-0000-4000-8000-000000000001",
            uuid.UUID("00000000-0000-4000-8000-000000000001"),
        ),
        ("src_created_at:ge:2026-01-05T10:00:00", dt.datetime(2026, 1, 5, 10, tzinfo=dt.UTC)),
        (
            "src_updated_at:lt:2026-01-05T10:00:00+05:30",
            dt.datetime.fromisoformat("2026-01-05T10:00:00+05:30"),
        ),
        ("dq_score:ge:0.5", decimal.Decimal("0.5")),
        (
            "batch_id:eq:00000000-0000-4000-8000-000000000002",
            uuid.UUID("00000000-0000-4000-8000-000000000002"),
        ),
        ("full_name:eq:a:b", "a:b"),  # only the first two colons separate
    ],
)
def test_filters_are_typed_by_the_field(raw: str, value: Any) -> None:
    [f] = parse("person", raw)
    assert f.value == value


def test_typed_filters_on_money_countries_and_currencies() -> None:
    fee, currency = parse("membership", "fee_minor:gt:150000", "currency:eq:inr")
    assert (fee.value, currency.value) == (150000, "INR")
    [country] = parse("party", "country_code:ne:in")
    assert (country.op, country.value) == ("ne", "IN")


def test_null_filters_take_no_value() -> None:
    assert parse("person", "email:null", "phone_e164:not_null") == [
        cq.Filter("email", "null"),
        cq.Filter("phone_e164", "not_null"),
    ]
    assert refused("person", "email:null:x") == "email:null takes no value."


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        ("nobody:eq:x", "'nobody' is not a field of person that can be filtered."),
        ("valid_from:eq:2026-01-01", "'valid_from' is not a field of person that can be filtered."),
        ("source_refs:eq:x", "'source_refs' is not a field of person that can be filtered."),
        ("full_name", f"full_name: {TEXT_OPS}"),
        ("full_name:gt:A", f"full_name: {TEXT_OPS}"),
        ("full_name:eq:", "full_name:eq needs a value."),
        ("full_name:eq", "full_name:eq needs a value."),
        ("gender:eq:robot", "gender: the value must be one of female, male, other, undisclosed."),
        ("date_of_birth:lt:31/01/1990", "date_of_birth: the value must be a date (YYYY-MM-DD)."),
        ("marketing_opt_in:eq:yes", "marketing_opt_in: the value must be true or false."),
        ("party_id:eq:not-a-uuid", "party_id: the value must be a record ID."),
        ("dq_score:gt:NaN", "dq_score: the value must be a number."),
        ("dq_score:gt:lots", "dq_score: the value must be a number."),
        ("full_name:contains:" + "x" * 201, "full_name: the value must be text of at most 200 characters."),
        (
            "batch_id:ne:00000000-0000-4000-8000-000000000002",
            "batch_id: use one of the operators eq (field:operator:value).",
        ),
    ],
)
def test_filters_the_entity_does_not_accept(raw: str, message: str) -> None:
    assert refused("person", raw) == message


def test_money_and_codes_are_checked() -> None:
    assert refused("membership", "fee_minor:gt:1.5") == (
        "fee_minor: the value must be a whole number of minor units (paise, cents)."
    )
    assert (
        refused("membership", "currency:eq:RUPEE")
        == "currency: the value must be a three-letter currency code."
    )
    assert (
        refused("party", "country_code:eq:IND")
        == "country_code: the value must be a two-letter country code."
    )
    assert refused("membership", "fee_base_minor:gt:1") == (
        "'fee_base_minor' is not a field of membership that can be filtered."
    )


def test_a_refusal_never_repeats_the_value() -> None:
    assert "secret-value" not in refused("person", "gender:eq:secret-value")


def test_at_most_ten_filters() -> None:
    with pytest.raises(cq.FilterError, match="At most 10 filters"):
        parse("person", *["email:not_null"] * 11)


def test_filters_become_sql_with_bound_values() -> None:
    params: dict[str, Any] = {}
    filters = parse(
        "person",
        "full_name:contains:50%_off\\",
        "gender:ne:male",
        "date_of_birth:ge:1990-01-01",
        "email:null",
        "phone_e164:not_null",
    )
    assert cq.filter_sql(filters, params) == [
        "full_name ILIKE :f0",
        "gender IS DISTINCT FROM :f1",
        "date_of_birth >= :f2",
        "email IS NULL",
        "phone_e164 IS NOT NULL",
    ]
    assert params == {"f0": "%50\\%\\_off\\\\%", "f1": "male", "f2": dt.date(1990, 1, 1)}


def test_reserved_words_are_quoted() -> None:
    e = entity("membership")
    params: dict[str, Any] = {}
    assert "status" in present(e)
    [f] = cq.parse_filters(e, ["status:eq:active"], present(e))
    assert cq.filter_sql([f], params) == ["status = :f0"]
    assert cq.filter_sql([cq.Filter("order", "null")], {}) == ['"order" IS NULL']


def test_counts_every_entity_in_one_query() -> None:
    sql = cq.count_sql([entity("party"), entity("person")])
    assert sql == (
        "SELECT 'party' AS entity, count(*) AS n FROM core.party WHERE is_current AND NOT is_deleted UNION ALL "
        "SELECT 'person' AS entity, count(*) AS n FROM core.person WHERE is_current AND NOT is_deleted"
    )


def test_values_keep_every_digit_and_iso_dates() -> None:
    stamp = dt.datetime(2026, 1, 5, 10, tzinfo=dt.UTC)
    record = uuid.UUID("00000000-0000-4000-8000-000000000003")
    assert [
        cq.jsonable(v) for v in (decimal.Decimal("0.900"), dt.date(2026, 1, 5), stamp, record, 7, None)
    ] == [
        "0.900",
        "2026-01-05",
        "2026-01-05T10:00:00+00:00",
        str(record),
        7,
        None,
    ]
    assert cq.document('[{"source_id": "s"}]') == [{"source_id": "s"}] and cq.document({"a": 1}) == {"a": 1}

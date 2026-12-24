"""Mapping templates (P2-T10, ADR-0067): each template fits the CBM, and the matcher picks the right one."""

from __future__ import annotations

import re
from collections.abc import Sequence

import pytest

from dcs_cbm.entities import CBM
from dcs_cbm.model import FieldType
from dcs_cbm.templates import (
    CURRENCY,
    TEMPLATES,
    Dsl,
    Role,
    Template,
    amazon_seller,
    freshdesk,
    freshsales,
    google_ads,
    google_analytics_4,
    hubspot,
    klaviyo,
    leadsquared,
    linkedin_ads,
    mailchimp,
    match,
    meta_ads,
    normalise,
    odoo,
    paypal,
    pipedrive,
    quickbooks_online,
    razorpay,
    salesforce,
    shopify,
    stripe,
    woocommerce,
    xero,
    zendesk,
    zoho_books,
    zoho_crm,
)
from dcs_cbm.templates.generic import CUSTOMER_LIST, INVOICE_REGISTER
from dcs_cbm.templates.tally import (
    COST_CENTRES,
    GODOWNS,
    LEDGER_ENTRIES,
    LEDGER_LIST,
    LEDGERS,
    STOCK_ITEMS,
    VOUCHERS,
    kept,
)

ENTITIES = {e.table: e for e in CBM.entities}
COL = re.compile(r'col\("([^"]+)"\)')


def reads(value: str | Dsl) -> set[str]:
    return {value} if isinstance(value, str) else set(COL.findall(value.text.replace(CURRENCY, '""')))


@pytest.mark.parametrize(
    ("header", "normalised"),
    [
        ("Invoice No.", "invoice no"),
        ("invoice_no", "invoice no"),
        ("InvoiceNo", "invoice no"),
        ("PartyName", "party name"),
        ("CUST-ID", "cust id"),
        ("@vchtype", "vchtype"),
        ("_parent_row", "parent row"),
        ("  E-mail  ", "e mail"),
        ("GSTIN/UIN", "gstin uin"),
        ("Invoice #", "invoice"),
        ("ग्राहक का नाम", "ग्राहक का नाम"),  # vowel signs and the virama are marks: kept
    ],
)
def test_headers_are_normalised(header: str, normalised: str) -> None:
    assert normalise(header) == normalised


@pytest.mark.parametrize("template", TEMPLATES, ids=lambda t: t.id)
def test_a_template_fits_the_cbm(template: Template) -> None:
    roles = {r.name for r in template.roles}
    assert len(roles) == len(template.roles), "role names are unique"
    assert next(iter(template.fields)) == template.target
    for entity, values in template.fields.items():
        definition = ENTITIES[entity]
        fields = {f.name: f for f in definition.fields}
        for name, value in values.items():
            assert name in fields, f"{entity}.{name}"
            assert fields[name].type not in (FieldType.REF, FieldType.SECRET), (
                f"{entity}.{name}: the worker writes refs"
            )
            assert reads(value) <= roles, f"{entity}.{name} reads a role the template does not name"
        if (
            entity != template.target and entity not in template.when
        ):  # one of those is told by what its row is
            assert any(
                f.type is FieldType.REF and f.spec.ref == template.target for f in definition.fields
            ), f"{entity} cannot hang from {template.target}"
    assert set(template.when) <= set(template.children)
    required = {r.name for r in template.roles if r.required}
    for condition in template.when.values():  # one that reads nothing, or a missing role, would say nothing
        assert condition is None or (reads(condition) and reads(condition) <= required)
    for f in ENTITIES[template.target].fields:
        if f.spec.required:
            filled = template.fields[template.target].get(f.name)
            assert filled is not None and reads(filled) <= required, (
                f"{template.target}.{f.name} needs required roles"
            )
    assert set(template.key) <= roles
    for dsl in template.row_filters:
        assert reads(dsl) <= roles


@pytest.mark.parametrize("template", TEMPLATES, ids=lambda t: t.id)
def test_a_templates_headers_are_normalised_and_its_own(template: Template) -> None:
    seen: dict[str, str] = {}
    for role in template.roles:
        for header in role.headers:
            assert normalise(header) == header, header
            assert seen.setdefault(header, role.name) == role.name, f"{header!r} fills two roles"
    for header in template.refuses:
        assert normalise(header) == header, header
        assert header not in seen, f"{header!r} is both a role's and refused"
    if template.stream is not None:
        assert normalise(template.stream) == template.stream


def test_ids_are_unique() -> None:
    assert len({t.id for t in TEMPLATES}) == len(TEMPLATES)


TALLY = [
    "@vchtype",
    "@action",
    "date",
    "guid",
    "narration",
    "vouchertypename",
    "vouchernumber",
    "partyledgername",
]
LINES = ["_parent_row", "_list", "ledgername", "isdeemedpositive", "amount"]
INVOICES = [
    "Invoice No",
    "Client",
    "Issue Date",
    "Due Date",
    "Currency",
    "Net",
    "VAT Rate",
    "VAT",
    "Gross",
    "Status",
]
CLIENTS = ["Company", "Company number", "Address", "Postcode", "Main contact", "Phone", "Country"]


def found(
    headers: Sequence[str | tuple[str, ...]],
    *,
    parser: str | None = None,
    stream: str = "data",
    unique: frozenset[str] | None = None,
    templates: Sequence[Template] = TEMPLATES,
) -> tuple[str | None, dict[str, str]]:
    columns = [(h,) if isinstance(h, str) else h for h in headers]
    names = {c[0] for c in columns}
    result = match(
        templates,
        columns,
        parser=parser,
        stream=stream,
        unique=lambda name: name in (names if unique is None else unique),
    )
    return (None, {}) if result is None else (result.template.id, dict(result.columns))


def test_tally_vouchers() -> None:
    template, columns = found(TALLY, parser="tally", stream="vouchers")
    assert template == VOUCHERS.id
    assert columns["action"] == "@action" and columns["voucher_type"] == "vouchertypename"
    assert "cancelled" not in columns  # an optional role the export lacks


def test_tally_ledger_entries() -> None:
    assert found(LINES, parser="tally", stream="vouchers / ledger entries")[0] == LEDGER_ENTRIES.id


def test_a_tally_template_needs_the_tally_parser_and_its_stream() -> None:
    assert found(TALLY, parser=None, stream="vouchers")[0] is None
    assert found(TALLY, parser="structured", stream="vouchers")[0] is None
    assert found(TALLY, parser="tally", stream="ledgers")[0] is None


def test_tally_ledgers_by_what_the_read_says_of_their_group() -> None:
    listed = ["@name", "@action", "parent", "openingbalance", "ledstatename"]
    assert found(listed, parser="tally", stream="ledgers") == (
        LEDGER_LIST.id,
        {"name": "@name", "parent": "parent", "opening": "openingbalance", "state": "ledstatename"},
    )
    template, columns = found([*listed, "guid", "_key", "_group"], parser="tally", stream="ledgers")
    assert template == LEDGERS.id
    assert (columns["key"], columns["group"], columns["parent"]) == ("_key", "_group", "parent")


def test_every_group_of_tallys_own_has_a_kind_and_only_those() -> None:
    kind = LEDGERS.fields["ledger_account"]["kind"]
    assert isinstance(kind, Dsl)
    named = dict(re.findall(r'"([^"]+)": "([a-z]+)"', kind.text))
    assert len(named) == 28 and set(named.values()) == {*ENTITIES["ledger_account"].field("kind").values}


def test_tally_stock_items_and_godowns() -> None:
    items = ["@name", "parent", "baseunits", "_key"]
    assert found(items, parser="tally", stream="stock items")[0] == STOCK_ITEMS.id
    assert found(["@name", "_key"], parser="tally", stream="godowns")[0] == GODOWNS.id


def test_tally_cost_centres_leave_the_payroll_out() -> None:
    template, columns = found(
        ["@name", "category", "parent", "forpayroll", "isemployeegroup", "_key"],
        parser="tally",
        stream="cost centres",
    )
    assert template == COST_CENTRES.id
    assert (columns["payroll"], columns["employee_group"]) == ("forpayroll", "isemployeegroup")
    assert [set(reads(f)) for f in COST_CENTRES.row_filters] == [{"payroll"}, {"employee_group"}]


def test_what_a_read_of_a_company_only_brings_along_is_kept() -> None:
    for stream in ("groups", "employees", "voucher types", "vouchers / ledger entries / bill allocations"):
        assert kept("tally", stream, keyed=True), stream
        assert not kept("tally", stream, keyed=False)  # a file's: a person sent it, and is asked
        assert not kept("postgres", stream, keyed=True)
    for template in (VOUCHERS, LEDGER_ENTRIES, LEDGERS, STOCK_ITEMS, GODOWNS, COST_CENTRES):
        assert template.stream is not None and not kept("tally", template.stream, keyed=True)
    assert not kept("tally", "vouchers / ledger entries", keyed=True)


# Bronze's columns for each Razorpay stream, as the connector's cassettes flatten them (the bookkeeping columns
# ``__dcs_*`` left out); tests/connector_templates maps the cassettes themselves
RAZORPAY = {
    "payments": [
        "id", "entity", "amount", "currency", "status", "order_id", "invoice_id", "method", "amount_refunded",
        "refund_status", "captured", "email", "contact", "fee", "tax", "error_code", "created_at",
        "acquirer_data.rrn", "card.last4", "card.network", "notes.channel", "upi.vpa",
    ],
    "orders": ["id", "entity", "amount", "amount_paid", "amount_due", "currency", "receipt", "status", "created_at"],
    "refunds": ["id", "entity", "amount", "currency", "payment_id", "receipt", "created_at", "status"],
    "settlements": ["id", "entity", "amount", "status", "fees", "tax", "utr", "created_at"],
    "invoices": [
        "id", "entity", "invoice_number", "customer_id", "customer_details.name", "customer_details.gstin",
        "order_id", "status", "expire_by", "issued_at", "date", "gross_amount", "tax_amount", "taxable_amount",
        "amount", "amount_paid", "amount_due", "currency", "type", "created_at",
    ],
    "customers": ["id", "entity", "name", "email", "contact", "gstin", "notes.segment", "created_at"],
    "subscriptions": [
        "id", "entity", "plan_id", "customer_id", "status", "current_start", "current_end", "quantity",
        "start_at", "end_at", "total_count", "paid_count", "created_at",
    ],
}  # fmt: skip
BY_STREAM = {t.stream: t for t in razorpay.TEMPLATES}


@pytest.mark.parametrize("stream", sorted(RAZORPAY))
def test_each_razorpay_stream_has_its_template(stream: str) -> None:
    template, columns = found(RAZORPAY[stream], parser="razorpay", stream=stream)
    assert template == BY_STREAM[stream].id
    assert columns == {role.name: role.name for role in BY_STREAM[stream].roles}  # each role, by its own name


def test_every_razorpay_template_is_tested() -> None:
    assert frozenset(RAZORPAY) == razorpay.STREAMS


def test_a_razorpay_batch_without_the_optional_fields_still_maps() -> None:
    # a batch of failed payments has no fee, tax or bank reference: Bronze has only the fields its records hold
    template, columns = found(
        ["id", "amount", "currency", "status", "created_at"], parser="razorpay", stream="payments"
    )
    assert template == razorpay.PAYMENTS.id and "fee" not in columns
    assert found(["id", "amount", "status", "created_at"], parser="razorpay", stream="payments")[0] is None


def test_a_razorpay_template_needs_the_connector_and_its_stream() -> None:
    assert found(RAZORPAY["payments"], parser=None, stream="payments")[0] is None
    assert found(RAZORPAY["payments"], parser="structured", stream="payments")[0] is None
    assert found(RAZORPAY["payments"], parser="razorpay", stream="disputes")[0] is None  # a stream with none
    # an invoice's line items are a child table: the rules and the reviewer map them
    items = ["_parent_row", "id", "name", "amount", "unit_amount", "currency", "quantity", "tax_rate"]
    assert found(items, parser="razorpay", stream="invoices line items")[0] is None


# Bronze's columns for each HubSpot stream with a template, as the connector's cassettes flatten them (child
# tables left out); tests/connector_templates maps the cassettes themselves
def _crm(*properties: str) -> list[str]:
    """A CRM object's columns: the properties the connector asks for, as ``properties.<name>``, beside its own."""
    names = [f"properties.{p}" for p in (*properties, "hs_object_id")]
    return ["id", *names, "createdAt", "updatedAt", "archived"]


HUBSPOT = {
    "calls": _crm(
        "hs_timestamp",
        "hs_call_title",
        "hs_call_direction",
        "hs_call_duration",
        "hs_call_status",
        "hubspot_owner_id",
        "hs_lastmodifieddate",
    ),
    "companies": _crm(
        "name",
        "domain",
        "website",
        "phone",
        "industry",
        "country",
        "city",
        "lifecyclestage",
        "type",
        "hubspot_owner_id",
        "createdate",
        "hs_lastmodifieddate",
    ),
    "contacts": _crm(
        "firstname",
        "lastname",
        "email",
        "phone",
        "jobtitle",
        "company",
        "lifecyclestage",
        "hs_lead_status",
        "hubspot_owner_id",
        "createdate",
        "lastmodifieddate",
    ),
    "deals": _crm(
        "dealname",
        "amount",
        "deal_currency_code",
        "pipeline",
        "dealstage",
        "closedate",
        "hs_is_closed",
        "hs_is_closed_won",
        "hs_deal_stage_probability",
        "closed_lost_reason",
        "hubspot_owner_id",
        "createdate",
        "hs_lastmodifieddate",
    ),
    "emails": _crm(
        "hs_timestamp",
        "hs_email_subject",
        "hs_email_direction",
        "hs_email_status",
        "hubspot_owner_id",
        "hs_lastmodifieddate",
    ),
    "meetings": _crm(
        "hs_timestamp",
        "hs_meeting_title",
        "hs_meeting_start_time",
        "hs_meeting_end_time",
        "hs_meeting_outcome",
        "hubspot_owner_id",
        "hs_lastmodifieddate",
    ),
    "notes": _crm("hs_timestamp", "hubspot_owner_id", "hs_lastmodifieddate"),
    "owners": [
        "id",
        "email",
        "firstName",
        "lastName",
        "userId",
        "userIdIncludingInactive",
        "createdAt",
        "updatedAt",
        "archived",
    ],
    "pipelines": ["id", "label", "displayOrder", "createdAt", "updatedAt", "archived"],
    "products": _crm(
        "name",
        "hs_sku",
        "price",
        "hs_cost_of_goods_sold",
        "hs_product_type",
        "hs_recurring_billing_period",
        "createdate",
        "hs_lastmodifieddate",
    ),
    "tasks": _crm(
        "hs_timestamp",
        "hs_task_subject",
        "hs_task_status",
        "hs_task_priority",
        "hs_task_type",
        "hubspot_owner_id",
        "hs_lastmodifieddate",
    ),
    "tickets": _crm(
        "subject",
        "hs_pipeline",
        "hs_pipeline_stage",
        "hs_ticket_priority",
        "hs_ticket_category",
        "source_type",
        "hubspot_owner_id",
        "createdate",
        "hs_lastmodifieddate",
        "closed_date",
        "hs_first_agent_message_sent_at",
    ),
}
HUBSPOT_BY_STREAM = {t.stream: t for t in hubspot.TEMPLATES}


@pytest.mark.parametrize("stream", sorted(HUBSPOT))
def test_each_hubspot_stream_has_its_template(stream: str) -> None:
    template, columns = found(HUBSPOT[stream], parser="hubspot", stream=stream)
    assert template == HUBSPOT_BY_STREAM[stream].id
    assert columns == {role.name: role.name for role in HUBSPOT_BY_STREAM[stream].roles}


def test_every_hubspot_template_is_tested() -> None:
    assert frozenset(HUBSPOT) == hubspot.STREAMS


def test_a_hubspot_template_needs_the_connector_and_its_stream() -> None:
    assert found(HUBSPOT["deals"], parser=None, stream="deals")[0] is None
    assert found(HUBSPOT["deals"], parser="razorpay", stream="deals")[0] is None
    assert found(HUBSPOT["calls"], parser="hubspot", stream="communications")[0] is None  # a stream with none
    # the stream, not the columns, says what an engagement is: every one has an ID and a time
    assert found(HUBSPOT["calls"], parser="hubspot", stream="notes")[0] == hubspot.NOTES.id
    # line items and the child tables have no template: the rules and the reviewer map them
    items = ["id", "properties.name", "properties.hs_product_id", "properties.quantity", "properties.price"]
    assert found(items, parser="hubspot", stream="line items")[0] is None
    stages = ["_parent_row", "id", "label", "displayOrder", "metadata.probability"]
    assert found(stages, parser="hubspot", stream="pipelines stages")[0] is None


# Bronze's columns for each stream of P4-T7c's connectors with a template, as their cassettes flatten them (child
# tables left out); tests/connector_templates maps the cassettes themselves
CRM_COLUMNS: dict[str, dict[str, list[str]]] = {
    "zoho_crm": {
        "accounts": [
            "id",
            "Account_Name",
            "Account_Type",
            "Industry",
            "Phone",
            "Website",
            "Billing_City",
            "Billing_Country",
            "Employees",
            "Owner.name",
            "Owner.id",
            "Created_Time",
            "Modified_Time",
        ],
        "calls": [
            "id",
            "Subject",
            "Call_Type",
            "Call_Start_Time",
            "Call_Duration",
            "Call_Result",
            "What_Id",
            "Who_Id.name",
            "Who_Id.id",
            "Owner.name",
            "Owner.id",
            "Created_Time",
            "Modified_Time",
            "What_Id.name",
            "What_Id.id",
            "Who_Id",
        ],
        "contacts": [
            "id",
            "First_Name",
            "Last_Name",
            "Full_Name",
            "Email",
            "Phone",
            "Mobile",
            "Title",
            "Department",
            "Account_Name.name",
            "Account_Name.id",
            "Lead_Source",
            "Owner.name",
            "Owner.id",
            "Created_Time",
            "Modified_Time",
            "Account_Name",
        ],
        "deals": [
            "id",
            "Deal_Name",
            "Amount",
            "Stage",
            "Probability",
            "Closing_Date",
            "Account_Name.name",
            "Account_Name.id",
            "Contact_Name.name",
            "Contact_Name.id",
            "Type",
            "Lead_Source",
            "Owner.name",
            "Owner.id",
            "Created_Time",
            "Modified_Time",
            "Contact_Name",
            "Account_Name",
        ],
        "events": [
            "id",
            "Event_Title",
            "Start_DateTime",
            "End_DateTime",
            "Venue",
            "All_day",
            "What_Id.name",
            "What_Id.id",
            "Owner.name",
            "Owner.id",
            "Created_Time",
            "Modified_Time",
            "What_Id",
        ],
        "leads": [
            "id",
            "First_Name",
            "Last_Name",
            "Full_Name",
            "Email",
            "Phone",
            "Mobile",
            "Company",
            "Designation",
            "Industry",
            "Lead_Source",
            "Lead_Status",
            "Owner.name",
            "Owner.id",
            "Created_Time",
            "Modified_Time",
        ],
        "products": [
            "id",
            "Product_Name",
            "Product_Code",
            "Product_Category",
            "Unit_Price",
            "Product_Active",
            "Owner.name",
            "Owner.id",
            "Created_Time",
            "Modified_Time",
        ],
        "tasks": [
            "id",
            "Subject",
            "Status",
            "Priority",
            "Due_Date",
            "Closed_Time",
            "What_Id.name",
            "What_Id.id",
            "Who_Id.name",
            "Who_Id.id",
            "Owner.name",
            "Owner.id",
            "Created_Time",
            "Modified_Time",
            "What_Id",
            "Who_Id",
        ],
        "users": [
            "id",
            "first_name",
            "last_name",
            "full_name",
            "email",
            "status",
            "role.name",
            "role.id",
            "profile.name",
            "profile.id",
            "created_time",
            "Modified_Time",
            "time_zone",
            "country",
        ],
    },
    "pipedrive": {
        "activities": [
            "id",
            "subject",
            "type",
            "owner_id",
            "deal_id",
            "person_id",
            "org_id",
            "lead_id",
            "project_id",
            "done",
            "due_date",
            "due_time",
            "duration",
            "busy",
            "add_time",
            "update_time",
            "marked_as_done_time",
            "is_deleted",
            "private",
            "priority",
            "location",
            "public_description",
            "participants",
        ],
        "deals": [
            "id",
            "title",
            "owner_id",
            "person_id",
            "org_id",
            "pipeline_id",
            "stage_id",
            "value",
            "currency",
            "add_time",
            "update_time",
            "stage_change_time",
            "is_deleted",
            "status",
            "probability",
            "lost_reason",
            "visible_to",
            "close_time",
            "won_time",
            "lost_time",
            "expected_close_date",
        ],
        "organizations": [
            "id",
            "name",
            "owner_id",
            "add_time",
            "update_time",
            "is_deleted",
            "visible_to",
            "address.value",
            "address.locality",
            "address.country",
            "address.postal_code",
            "address",
        ],
        "persons": [
            "id",
            "name",
            "first_name",
            "last_name",
            "owner_id",
            "org_id",
            "add_time",
            "update_time",
            "is_deleted",
            "visible_to",
        ],
        "pipelines": [
            "id",
            "name",
            "order_nr",
            "is_deleted",
            "is_deal_probability_enabled",
            "add_time",
            "update_time",
            "is_selected",
        ],
        "products": [
            "id",
            "name",
            "code",
            "unit",
            "tax",
            "category",
            "owner_id",
            "is_linkable",
            "is_deleted",
            "visible_to",
            "add_time",
            "update_time",
        ],
        "stages": [
            "id",
            "order_nr",
            "name",
            "is_deleted",
            "deal_probability",
            "pipeline_id",
            "is_deal_rot_enabled",
            "days_to_rotten",
            "add_time",
            "update_time",
        ],
        "users": [
            "id",
            "name",
            "default_currency",
            "locale",
            "lang",
            "email",
            "phone",
            "activated",
            "last_login",
            "created",
            "modified",
            "has_created_company",
            "active_flag",
            "timezone_name",
            "timezone_offset",
            "role_id",
            "icon_url",
            "is_you",
            "is_deleted",
        ],
    },
    "salesforce": {
        "accounts": [
            "attributes.type",
            "attributes.url",
            "Id",
            "Name",
            "Type",
            "Industry",
            "AccountNumber",
            "Phone",
            "Website",
            "BillingCity",
            "BillingCountry",
            "NumberOfEmployees",
            "OwnerId",
            "ParentId",
            "CreatedDate",
            "LastModifiedDate",
            "SystemModstamp",
        ],
        "cases": [
            "attributes.type",
            "attributes.url",
            "Id",
            "CaseNumber",
            "Subject",
            "Status",
            "Priority",
            "Origin",
            "Type",
            "Reason",
            "IsClosed",
            "ClosedDate",
            "AccountId",
            "ContactId",
            "OwnerId",
            "CreatedDate",
            "LastModifiedDate",
            "SystemModstamp",
        ],
        "contacts": [
            "attributes.type",
            "attributes.url",
            "Id",
            "AccountId",
            "FirstName",
            "LastName",
            "Name",
            "Email",
            "Phone",
            "MobilePhone",
            "Title",
            "Department",
            "LeadSource",
            "OwnerId",
            "CreatedDate",
            "LastModifiedDate",
            "SystemModstamp",
        ],
        "events": [
            "Id",
            "Subject",
            "StartDateTime",
            "EndDateTime",
            "DurationInMinutes",
            "IsAllDayEvent",
            "Location",
            "WhoId",
            "WhatId",
            "OwnerId",
            "CreatedDate",
            "LastModifiedDate",
            "SystemModstamp",
        ],
        "leads": [
            "attributes.type",
            "attributes.url",
            "Id",
            "FirstName",
            "LastName",
            "Name",
            "Company",
            "Email",
            "Phone",
            "Title",
            "Status",
            "LeadSource",
            "Industry",
            "IsConverted",
            "ConvertedDate",
            "OwnerId",
            "CreatedDate",
            "LastModifiedDate",
            "SystemModstamp",
        ],
        "opportunities": [
            "attributes.type",
            "attributes.url",
            "Id",
            "Name",
            "AccountId",
            "Amount",
            "StageName",
            "Probability",
            "CloseDate",
            "Type",
            "LeadSource",
            "IsClosed",
            "IsWon",
            "ForecastCategory",
            "OwnerId",
            "CreatedDate",
            "LastModifiedDate",
            "SystemModstamp",
        ],
        "products": [
            "attributes.type",
            "attributes.url",
            "Id",
            "Name",
            "ProductCode",
            "Family",
            "IsActive",
            "CreatedDate",
            "LastModifiedDate",
            "SystemModstamp",
        ],
        "tasks": [
            "Id",
            "Subject",
            "Status",
            "Priority",
            "ActivityDate",
            "TaskSubtype",
            "CallType",
            "CallDurationInSeconds",
            "IsClosed",
            "WhoId",
            "WhatId",
            "OwnerId",
            "CreatedDate",
            "LastModifiedDate",
            "SystemModstamp",
        ],
        "users": [
            "attributes.type",
            "attributes.url",
            "Id",
            "Name",
            "FirstName",
            "LastName",
            "Email",
            "Title",
            "Department",
            "IsActive",
            "ManagerId",
            "CreatedDate",
            "LastModifiedDate",
            "SystemModstamp",
        ],
    },
    "freshsales": {
        "contacts": [
            "id",
            "first_name",
            "last_name",
            "display_name",
            "email",
            "job_title",
            "work_number",
            "mobile_number",
            "city",
            "country",
            "time_zone",
            "lead_score",
            "last_contacted",
            "open_deals_amount",
            "owner_id",
            "created_at",
            "updated_at",
        ],
        "deals": [
            "id",
            "name",
            "amount",
            "base_currency_amount",
            "expected_close",
            "closed_date",
            "stage_updated_time",
            "probability",
            "deal_pipeline_id",
            "deal_stage_id",
            "sales_account_id",
            "owner_id",
            "currency_id",
            "age",
            "expected_deal_value",
            "created_at",
            "updated_at",
        ],
        "sales_accounts": [
            "id",
            "name",
            "city",
            "country",
            "number_of_employees",
            "annual_revenue",
            "website",
            "phone",
            "industry_type_id",
            "business_type_id",
            "open_deals_amount",
            "open_deals_count",
            "last_contacted",
            "owner_id",
            "created_at",
            "updated_at",
        ],
        "sales_activities": [
            "id",
            "title",
            "sales_activity_type_id",
            "sales_activity_outcome_id",
            "start_date",
            "end_date",
            "owner_id",
            "targetable_id",
            "targetable_type",
            "creater_id",
            "location",
            "created_at",
            "updated_at",
        ],
    },
    "leadsquared": {
        "activities": [
            "Id",
            "EventCode",
            "EventName",
            "ActivityScore",
            "CreatedOn",
            "ModifiedOn",
            "ActivityType",
            "IsEmailType",
            "Type",
            "RelatedProspectId",
        ],
        "leads": [
            "ProspectID",
            "FirstName",
            "LastName",
            "EmailAddress",
            "Phone",
            "Mobile",
            "Company",
            "JobTitle",
            "Source",
            "ProspectStage",
            "OwnerId",
            "CreatedOn",
            "ModifiedOn",
        ],
        "users": [
            "ID",
            "FirstName",
            "LastName",
            "EmailAddress",
            "Role",
            "StatusCode",
            "Tag",
            "IsPhoneCallAgent",
        ],
    },
    "quickbooks_online": {
        "accounts": [
            "Id",
            "SyncToken",
            "Name",
            "AcctNum",
            "AccountType",
            "AccountSubType",
            "Classification",
            "Active",
            "CurrentBalance",
            "CurrencyRef.value",
            "CurrencyRef.name",
            "MetaData.CreateTime",
            "MetaData.LastUpdatedTime",
        ],
        "bills": [
            "Id",
            "SyncToken",
            "DocNumber",
            "TxnDate",
            "DueDate",
            "VendorRef.value",
            "VendorRef.name",
            "CurrencyRef.value",
            "CurrencyRef.name",
            "TotalAmt",
            "Balance",
            "MetaData.CreateTime",
            "MetaData.LastUpdatedTime",
        ],
        "credit_memos": [
            "Id",
            "SyncToken",
            "DocNumber",
            "TxnDate",
            "CustomerRef.value",
            "CustomerRef.name",
            "CurrencyRef.value",
            "CurrencyRef.name",
            "TotalAmt",
            "RemainingCredit",
            "MetaData.CreateTime",
            "MetaData.LastUpdatedTime",
            "CurrencyRef",
        ],
        "customers": [
            "Id",
            "SyncToken",
            "DisplayName",
            "GivenName",
            "FamilyName",
            "CompanyName",
            "PrimaryEmailAddr.Address",
            "PrimaryPhone.FreeFormNumber",
            "Active",
            "Balance",
            "CurrencyRef.value",
            "CurrencyRef.name",
            "MetaData.CreateTime",
            "MetaData.LastUpdatedTime",
            "PrimaryPhone",
            "PrimaryEmailAddr",
        ],
        "invoices": [
            "Id",
            "SyncToken",
            "DocNumber",
            "TxnDate",
            "DueDate",
            "CustomerRef.value",
            "CustomerRef.name",
            "CurrencyRef.value",
            "CurrencyRef.name",
            "TotalAmt",
            "Balance",
            "MetaData.CreateTime",
            "MetaData.LastUpdatedTime",
            "CurrencyRef",
        ],
        "items": [
            "Id",
            "SyncToken",
            "Name",
            "Sku",
            "Type",
            "UnitPrice",
            "PurchaseCost",
            "Active",
            "MetaData.CreateTime",
            "MetaData.LastUpdatedTime",
        ],
        "payments": [
            "Id",
            "SyncToken",
            "TxnDate",
            "CustomerRef.value",
            "CustomerRef.name",
            "CurrencyRef.value",
            "CurrencyRef.name",
            "TotalAmt",
            "UnappliedAmt",
            "PaymentRefNum",
            "MetaData.CreateTime",
            "MetaData.LastUpdatedTime",
            "CurrencyRef",
        ],
        "vendors": [
            "Id",
            "SyncToken",
            "DisplayName",
            "CompanyName",
            "PrimaryEmailAddr.Address",
            "PrimaryPhone.FreeFormNumber",
            "Active",
            "Balance",
            "CurrencyRef.value",
            "CurrencyRef.name",
            "MetaData.CreateTime",
            "MetaData.LastUpdatedTime",
            "PrimaryEmailAddr",
            "PrimaryPhone",
        ],
    },
    "xero": {
        "accounts": ["AccountID", "Code", "Name", "Type", "TaxType", "Status", "Class", "UpdatedDateUTC"],
        "bills": [
            "Type",
            "InvoiceID",
            "InvoiceNumber",
            "Reference",
            "Contact.ContactID",
            "Contact.Name",
            "Date",
            "DueDate",
            "Status",
            "LineAmountTypes",
            "SubTotal",
            "TotalTax",
            "Total",
            "AmountDue",
            "AmountPaid",
            "CurrencyCode",
            "UpdatedDateUTC",
        ],
        "contacts": [
            "ContactID",
            "ContactNumber",
            "AccountNumber",
            "ContactStatus",
            "Name",
            "FirstName",
            "LastName",
            "EmailAddress",
            "IsSupplier",
            "IsCustomer",
            "DefaultCurrency",
            "UpdatedDateUTC",
        ],
        "credit_notes": [
            "Type",
            "CreditNoteID",
            "CreditNoteNumber",
            "Contact.ContactID",
            "Contact.Name",
            "Date",
            "Status",
            "SubTotal",
            "TotalTax",
            "Total",
            "RemainingCredit",
            "CurrencyCode",
            "UpdatedDateUTC",
        ],
        "invoices": [
            "Type",
            "InvoiceID",
            "InvoiceNumber",
            "Reference",
            "Contact.ContactID",
            "Contact.Name",
            "Date",
            "DueDate",
            "Status",
            "LineAmountTypes",
            "SubTotal",
            "TotalTax",
            "Total",
            "AmountDue",
            "AmountPaid",
            "CurrencyCode",
            "UpdatedDateUTC",
        ],
        "payments": [
            "PaymentID",
            "Date",
            "Amount",
            "Reference",
            "Status",
            "PaymentType",
            "UpdatedDateUTC",
            "Invoice.InvoiceID",
            "Invoice.InvoiceNumber",
            "Invoice.CurrencyCode",
        ],
        "users": [
            "UserID",
            "EmailAddress",
            "FirstName",
            "LastName",
            "UpdatedDateUTC",
            "IsSubscriber",
            "OrganisationRole",
        ],
    },
    "zoho_books": {
        "bills": [
            "bill_id",
            "bill_number",
            "vendor_id",
            "vendor_name",
            "status",
            "date",
            "due_date",
            "currency_code",
            "total",
            "balance",
            "last_modified_time",
        ],
        "chart_of_accounts": [
            "account_id",
            "account_name",
            "account_code",
            "account_type",
            "is_active",
            "is_user_created",
            "last_modified_time",
        ],
        "contacts": [
            "contact_id",
            "contact_name",
            "company_name",
            "contact_type",
            "status",
            "currency_code",
            "outstanding_receivable_amount",
            "last_modified_time",
        ],
        "credit_notes": [
            "creditnote_id",
            "creditnote_number",
            "status",
            "date",
            "customer_id",
            "customer_name",
            "currency_code",
            "total",
            "balance",
        ],
        "customer_payments": [
            "payment_id",
            "payment_number",
            "invoice_number",
            "date",
            "payment_mode",
            "amount",
            "bcy_amount",
            "reference_number",
            "customer_id",
            "customer_name",
        ],
        "invoices": [
            "invoice_id",
            "invoice_number",
            "status",
            "date",
            "due_date",
            "customer_id",
            "customer_name",
            "currency_code",
            "total",
            "balance",
            "last_modified_time",
        ],
        "items": ["item_id", "name", "status", "rate", "unit", "sku", "product_type", "tax_percentage"],
    },
    "odoo": {
        "bills": [
            "id",
            "name",
            "move_type",
            "state",
            "payment_state",
            "partner_id.id",
            "partner_id.name",
            "invoice_date",
            "invoice_date_due",
            "currency_id.id",
            "currency_id.name",
            "amount_untaxed",
            "amount_tax",
            "amount_total",
            "amount_residual",
            "create_date",
            "write_date",
        ],
        "crm_leads": [
            "id",
            "name",
            "type",
            "contact_name",
            "partner_name",
            "email_from",
            "phone",
            "stage_id.id",
            "stage_id.name",
            "active",
            "create_date",
            "write_date",
            "stage_id",
        ],
        "invoices": [
            "id",
            "name",
            "move_type",
            "state",
            "payment_state",
            "partner_id.id",
            "partner_id.name",
            "invoice_date",
            "invoice_date_due",
            "currency_id.id",
            "currency_id.name",
            "amount_untaxed",
            "amount_tax",
            "amount_total",
            "amount_residual",
            "create_date",
            "write_date",
        ],
        "partners": [
            "id",
            "name",
            "display_name",
            "is_company",
            "email",
            "phone",
            "mobile",
            "vat",
            "city",
            "zip",
            "country_id.id",
            "country_id.name",
            "customer_rank",
            "supplier_rank",
            "active",
            "create_date",
            "write_date",
            "country_id",
        ],
        "payments": [
            "id",
            "name",
            "payment_type",
            "partner_type",
            "partner_id.id",
            "partner_id.name",
            "amount",
            "currency_id.id",
            "currency_id.name",
            "date",
            "state",
            "create_date",
            "write_date",
        ],
        "products": [
            "id",
            "name",
            "default_code",
            "type",
            "list_price",
            "standard_price",
            "categ_id.id",
            "categ_id.name",
            "active",
            "create_date",
            "write_date",
        ],
        "sale_orders": [
            "id",
            "name",
            "partner_id.id",
            "partner_id.name",
            "date_order",
            "state",
            "amount_untaxed",
            "amount_tax",
            "amount_total",
            "currency_id.id",
            "currency_id.name",
            "create_date",
            "write_date",
        ],
    },
    "stripe": {
        "charges": [
            "id",
            "object",
            "amount",
            "amount_captured",
            "amount_refunded",
            "currency",
            "status",
            "paid",
            "refunded",
            "captured",
            "created",
            "customer",
            "description",
            "payment_intent",
            "payment_method_details.type",
            "balance_transaction",
            "disputed",
            "livemode",
        ],
        "customers": [
            "id",
            "object",
            "name",
            "email",
            "phone",
            "created",
            "currency",
            "balance",
            "delinquent",
            "livemode",
        ],
        "invoices": [
            "id",
            "object",
            "number",
            "status",
            "customer",
            "customer_email",
            "customer_name",
            "currency",
            "amount_due",
            "amount_paid",
            "amount_remaining",
            "subtotal",
            "total",
            "total_excluding_tax",
            "created",
            "due_date",
            "period_start",
            "period_end",
            "status_transitions.finalized_at",
            "status_transitions.paid_at",
            "status_transitions.voided_at",
            "status_transitions.marked_uncollectible_at",
        ],
        "refunds": [
            "id",
            "object",
            "amount",
            "currency",
            "charge",
            "payment_intent",
            "balance_transaction",
            "created",
            "status",
            "reason",
        ],
    },
    "paypal": {
        "transactions": [
            "transaction_info.paypal_account_id",
            "transaction_info.transaction_id",
            "transaction_info.transaction_event_code",
            "transaction_info.transaction_initiation_date",
            "transaction_info.transaction_updated_date",
            "transaction_info.transaction_amount.currency_code",
            "transaction_info.transaction_amount.value",
            "transaction_info.transaction_status",
            "transaction_info.invoice_id",
            "transaction_info.custom_field",
            "transaction_info.fee_amount.currency_code",
            "transaction_info.fee_amount.value",
            "payer_info.account_id",
            "payer_info.email_address",
            "payer_info.payer_status",
            "payer_info.payer_name.alternate_full_name",
            "payer_info.country_code",
        ]
    },
    "shopify": {
        "orders": [
            "id",
            "name",
            "createdAt",
            "updatedAt",
            "processedAt",
            "cancelledAt",
            "test",
            "displayFinancialStatus",
            "displayFulfillmentStatus",
            "currencyCode",
            "totalPriceSet.shopMoney.amount",
            "totalPriceSet.shopMoney.currencyCode",
            "subtotalPriceSet.shopMoney.amount",
            "subtotalPriceSet.shopMoney.currencyCode",
            "totalTaxSet.shopMoney.amount",
            "totalTaxSet.shopMoney.currencyCode",
            "totalDiscountsSet.shopMoney.amount",
            "totalDiscountsSet.shopMoney.currencyCode",
            "totalRefundedSet.shopMoney.amount",
            "totalRefundedSet.shopMoney.currencyCode",
            "customer.id",
            "customer",
        ],
        "customers": [
            "id",
            "firstName",
            "lastName",
            "createdAt",
            "updatedAt",
            "numberOfOrders",
            "state",
            "defaultEmailAddress.emailAddress",
            "defaultPhoneNumber.phoneNumber",
            "amountSpent.amount",
            "amountSpent.currencyCode",
            "defaultPhoneNumber",
        ],
        "products": ["id", "title", "handle", "status", "productType", "vendor", "createdAt", "updatedAt"],
    },
    "woocommerce": {
        "orders": [
            "id",
            "status",
            "currency",
            "discount_total",
            "shipping_total",
            "total",
            "total_tax",
            "customer_id",
            "payment_method",
            "payment_method_title",
            "created_via",
            "number",
            "date_created_gmt",
            "date_modified_gmt",
            "date_completed_gmt",
            "date_paid_gmt",
        ],
        "customers": [
            "id",
            "date_created_gmt",
            "date_modified_gmt",
            "email",
            "first_name",
            "last_name",
            "role",
            "is_paying_customer",
        ],
        "products": [
            "id",
            "name",
            "slug",
            "sku",
            "type",
            "status",
            "price",
            "regular_price",
            "date_created_gmt",
            "date_modified_gmt",
        ],
    },
    "amazon_seller": {
        "orders": [
            "orderId",
            "createdTime",
            "lastUpdatedTime",
            "salesChannel.channelName",
            "salesChannel.marketplaceId",
            "salesChannel.marketplaceName",
            "fulfillment.fulfillmentStatus",
            "fulfillment.fulfilledBy",
            "proceeds.grandTotal.amount",
            "proceeds.grandTotal.currencyCode",
        ]
    },
    "google_ads": {
        "ad_performance": [
            "customer.resourceName",
            "customer.id",
            "customer.currencyCode",
            "campaign.resourceName",
            "campaign.id",
            "campaign.name",
            "adGroup.resourceName",
            "adGroup.id",
            "adGroup.name",
            "adGroupAd.resourceName",
            "adGroupAd.status",
            "adGroupAd.ad.resourceName",
            "adGroupAd.ad.id",
            "adGroupAd.ad.name",
            "metrics.impressions",
            "metrics.clicks",
            "metrics.costMicros",
            "metrics.conversions",
            "metrics.conversionsValue",
            "segments.date",
            "rowKey",
        ]
    },
    "meta_ads": {
        "ad_insights": [
            "date_start",
            "date_stop",
            "account_id",
            "account_currency",
            "campaign_id",
            "campaign_name",
            "adset_id",
            "adset_name",
            "ad_id",
            "ad_name",
            "impressions",
            "reach",
            "spend",
            "clicks",
            "purchases",
            "purchase_value",
            "rowKey",
        ]
    },
    "linkedin_ads": {
        "creative_analytics": [
            "dateRange.start.year",
            "dateRange.start.month",
            "dateRange.start.day",
            "dateRange.end.year",
            "dateRange.end.month",
            "dateRange.end.day",
            "impressions",
            "landingPageClicks",
            "costInLocalCurrency",
            "clicks",
            "externalWebsiteConversions",
            "date",
            "creative",
            "currency",
            "rowKey",
        ]
    },
    "google_analytics_4": {
        "traffic_daily": [
            "date",
            "sessionSource",
            "sessionMedium",
            "sessionCampaignName",
            "deviceCategory",
            "sessions",
            "totalUsers",
            "newUsers",
            "screenPageViews",
            "engagedSessions",
            "keyEvents",
            "totalRevenue",
            "currency",
            "rowKey",
        ]
    },
    "mailchimp": {
        "members": [
            "id",
            "email_address",
            "status",
            "merge_fields.FNAME",
            "merge_fields.LNAME",
            "merge_fields.PHONE",
            "timestamp_signup",
            "timestamp_opt",
            "last_changed",
            "member_rating",
            "location.country_code",
        ],
        "campaigns": [
            "id",
            "web_id",
            "type",
            "status",
            "send_time",
            "create_time",
            "emails_sent",
            "recipients.list_id",
            "settings.subject_line",
            "settings.title",
            "report_summary.opens",
            "report_summary.unique_opens",
            "report_summary.open_rate",
            "report_summary.clicks",
            "report_summary.subscriber_clicks",
            "report_summary.click_rate",
        ],
    },
    "klaviyo": {
        "profiles": [
            "id",
            "type",
            "email",
            "phone_number",
            "first_name",
            "last_name",
            "external_id",
            "created",
            "updated",
            "location.country",
        ]
    },
    "freshdesk": {
        "tickets": [
            "id",
            "subject",
            "status",
            "priority",
            "source",
            "type",
            "requester_id",
            "responder_id",
            "group_id",
            "company_id",
            "created_at",
            "updated_at",
            "due_by",
            "fr_due_by",
            "is_escalated",
        ]
    },
    "zendesk": {
        "tickets": [
            "id",
            "subject",
            "status",
            "priority",
            "type",
            "via.channel",
            "requester_id",
            "assignee_id",
            "organization_id",
            "group_id",
            "created_at",
            "updated_at",
        ]
    },
}
CRM_MODULES = {
    "zoho_crm": zoho_crm,
    "pipedrive": pipedrive,
    "salesforce": salesforce,
    "freshsales": freshsales,
    "leadsquared": leadsquared,
    "quickbooks_online": quickbooks_online,
    "xero": xero,
    "zoho_books": zoho_books,
    "odoo": odoo,
    "stripe": stripe,
    "paypal": paypal,
    "shopify": shopify,
    "woocommerce": woocommerce,
    "amazon_seller": amazon_seller,
    "google_ads": google_ads,
    "meta_ads": meta_ads,
    "linkedin_ads": linkedin_ads,
    "google_analytics_4": google_analytics_4,
    "mailchimp": mailchimp,
    "klaviyo": klaviyo,
    "freshdesk": freshdesk,
    "zendesk": zendesk,
}


@pytest.mark.parametrize(
    ("connector", "stream"), [(c, s) for c, streams in CRM_COLUMNS.items() for s in sorted(streams)]
)
def test_each_crm_stream_has_its_template(connector: str, stream: str) -> None:
    by_stream = {t.stream: t for t in CRM_MODULES[connector].TEMPLATES}
    template, columns = found(CRM_COLUMNS[connector][stream], parser=connector, stream=stream)
    assert template == by_stream[normalise(stream)].id
    assert columns == {role.name: role.name for role in by_stream[normalise(stream)].roles}


def test_every_crm_template_is_tested() -> None:
    assert {c: frozenset(map(normalise, s)) for c, s in CRM_COLUMNS.items()} == {
        c: m.STREAMS for c, m in CRM_MODULES.items()
    }


def test_a_crm_template_needs_its_connector_and_its_stream() -> None:
    deals = CRM_COLUMNS["zoho_crm"]["deals"]
    assert found(deals, parser=None, stream="deals")[0] is None
    assert found(deals, parser="hubspot", stream="deals")[0] is None
    assert found(deals, parser="zoho_crm", stream="potentials")[0] is None
    # Pipedrive's people keep their e-mails and phones in child tables: the rules and the reviewer map them
    emails = ["_parent_row", "value", "primary", "label"]
    assert found(emails, parser="pipedrive", stream="persons emails")[0] is None


def test_an_invoice_register() -> None:
    template, columns = found(INVOICES)
    assert template == INVOICE_REGISTER.id
    assert columns == {
        "number": "Invoice No",
        "date": "Issue Date",
        "total": "Gross",
        "customer": "Client",
        "due": "Due Date",
        "currency": "Currency",
        "net": "Net",
        "tax": "VAT",
        "status": "Status",
    }


def test_a_register_whose_number_repeats_is_left_to_the_rules() -> None:
    every = frozenset(INVOICES) - {"Invoice No"}
    assert found(INVOICES, unique=every)[0] is None


@pytest.mark.parametrize("refused", ["Payment Mode", "Receipt No", "Item Name", "Qty"])
def test_a_register_of_payments_or_items_is_refused(refused: str) -> None:
    assert found([*INVOICES, refused])[0] is None


def test_a_register_needs_its_number_date_total_and_one_more() -> None:
    assert found(["Invoice No", "Date", "Total"])[0] is None
    assert found(["Invoice No", "Date", "Total", "Customer"])[0] == INVOICE_REGISTER.id
    assert found(["Invoice No", "Date", "Customer", "Amount"])[0] is None  # "amount" alone is not a total


def test_a_customer_list() -> None:
    template, columns = found(CLIENTS)
    assert template == CUSTOMER_LIST.id
    assert columns == {
        "name": "Company",
        "phone": "Phone",
        "address": "Address",
        "postal_code": "Postcode",
        "country": "Country",
    }


def test_a_customer_list_is_keyed_by_its_code_else_its_unique_name() -> None:
    headers = ["PartyID", "PartyName", "Town", "Phone"]
    result = match(TEMPLATES, [(h,) for h in headers], parser=None, stream="Parties", unique=lambda n: True)
    assert result is not None and result.key == "code" and result.columns["code"] == "PartyID"
    no_code = ["Customer Name", "Email", "Phone"]
    assert found(no_code)[0] == CUSTOMER_LIST.id
    assert found(no_code, unique=frozenset({"Email", "Phone"}))[0] is None


def test_an_order_export_is_not_a_customer_list() -> None:
    orders = ["Order ID", "Order Date", "Customer Name", "Customer Phone", "Address", "Pincode", "State"]
    assert found(orders)[0] is None


def test_the_file_header_counts_when_bronze_renamed_the_column() -> None:
    columns = [("invoice_no", "Invoice No"), ("date",), ("total",), ("customer",)]
    template, roles = found(columns)
    assert template == INVOICE_REGISTER.id and roles["number"] == "invoice_no"


def test_a_header_matches_whole_and_a_column_fills_one_role() -> None:
    # "Due Date" is not "date"; "Invoice" names the number and cannot also be another role
    assert found(["Invoice", "Due Date", "Total", "Customer"])[0] is None
    template, roles = found(["Invoice", "Date", "Due Date", "Total"])
    assert template == INVOICE_REGISTER.id and roles["date"] == "Date" and roles["due"] == "Due Date"


def test_a_template_bound_to_a_parser_wins_then_the_one_with_more_roles() -> None:
    generic = Template(
        name="generic_vouchers",
        version=1,
        description="",
        target="journal_entry",
        roles=tuple(Role(h, (h,), required=True) for h in ("date", "guid", "narration", "vouchernumber")),
        fields={"journal_entry": {"narration": "narration"}},
    )
    assert found(TALLY, parser="tally", stream="vouchers", templates=[generic, VOUCHERS])[0] == VOUCHERS.id
    fewer = Template(
        name="fewer",
        version=1,
        description="",
        target="journal_entry",
        roles=(Role("date", ("date",), required=True),),
        fields={"journal_entry": {"narration": "date"}},
    )
    assert found(TALLY, templates=[fewer, generic])[0] == generic.id

"""Salesforce's streams (P4-T7c, ADR-0130): a template per stream the CBM has a place for, so a Salesforce sync maps
with no model (plan D9).

Each is bound to the connector (parser ``salesforce``) and to its stream, and reads the columns Bronze writes from an
object's records: its fields under their API names (only those the connector's SOQL names), and ``attributes.type``
and ``attributes.url`` from a REST read, which no template reads. What the templates rely on:

* **Times** are ISO 8601 in UTC (``2026-01-30T12:30:00.000+0000``, ``parse_datetime``); dates are ``YYYY-MM-DD``.
* **Money**: an opportunity's amount is in the org's currency, which DCS takes to be the organisation's books'
  (multi-currency orgs are a later version's: ADR-0130 §6).
* **Picklists** are Salesforce's default values (a lead's status, an account's type, a case's status, priority and
  origin, a task's status), mapped to the CBM's words; a value an org added is ``other``. An opportunity is won when
  ``IsWon``, lost when closed and not won, else open.
* **Probability** is a percentage in Salesforce and a fraction in the CBM; the DSL does no arithmetic, so it stays in
  ``attributes``, as do the links (owners, an opportunity's account, a task's ``WhoId`` and ``WhatId``): a spec writes
  references only to the records it creates.

Tasks and events come from the Bulk API as CSV: the same columns, every value text. Every stream has a template.
"""

from __future__ import annotations

from dcs_cbm.templates.format import CURRENCY, Dsl, Role, Template, normalise

PARSER = "salesforce"


def _role(name: str, *, required: bool = False) -> Role:
    """A Salesforce field, by its Bronze column's name."""
    return Role(name, (normalise(name),), required)


def _at(role: str) -> str:
    return f'parse_datetime(col("{role}"), "ISO 8601")'


def _true(role: str) -> str:
    return f'regex_match(col("{role}"), "^true$")'


def _map(role: str, pairs: dict[str, str], default: str = "other") -> str:
    written = ", ".join(f'"{k}": "{v}"' for k, v in pairs.items())
    return f'map_values(col("{role}"), {{{written}}}, "{default}")'


ACCOUNT_STAGE = {"Prospect": "prospect", "Customer - Direct": "active", "Customer - Channel": "active"}

ACCOUNTS = Template(
    name="salesforce_accounts",
    version=1,
    description="Salesforce accounts: one row per company",
    target="party",
    parser=PARSER,
    stream="accounts",
    roles=(
        _role("Id", required=True),
        _role("Name", required=True),
        _role("Type"),
        _role("Industry"),
        _role("Phone"),
        _role("Website"),
        _role("CreatedDate"),
    ),
    fields={
        "party": {
            "name": "Name",
            "code": "Id",
            "type": Dsl('"b2b"'),
            "industry": "Industry",
            "lifecycle_stage": Dsl(_map("Type", ACCOUNT_STAGE)),
            "phone_e164": "Phone",
            "website": "Website",
            "first_seen_at": Dsl(_at("CreatedDate")),
        },
    },
    key=("Id",),
    min_roles=2,
)

CONTACTS = Template(
    name="salesforce_contacts",
    version=1,
    description="Salesforce contacts: one row per person at an account",
    target="person",
    parser=PARSER,
    stream="contacts",
    roles=(
        _role("Id", required=True),
        _role("Name", required=True),
        _role("FirstName"),
        _role("LastName"),
        _role("Email"),
        _role("Phone"),
        _role("Title"),
    ),
    fields={
        "person": {
            "code": "Id",
            "full_name": "Name",
            "first_name": "FirstName",
            "last_name": "LastName",
            "email": "Email",
            "phone_e164": "Phone",  # E.164 from the transform; a mobile number stays in attributes
            "job_title": "Title",
        },
    },
    key=("Id",),
    min_roles=2,
)

LEAD_STATUS = {
    "Open - Not Contacted": "new",
    "Working - Contacted": "contacted",
    "Closed - Converted": "converted",
    "Closed - Not Converted": "lost",
}

LEADS = Template(
    name="salesforce_leads",
    version=1,
    description="Salesforce leads: one row per lead",
    target="lead",
    parser=PARSER,
    stream="leads",
    roles=(
        _role("Id", required=True),
        _role("Name", required=True),
        _role("Company"),
        _role("Email"),
        _role("Phone"),
        _role("Status"),
        _role("LeadSource"),
        _role("IsConverted"),
    ),
    fields={
        "lead": {
            "code": "Id",
            "full_name": "Name",
            "company_name": "Company",
            "email": "Email",
            "phone_e164": "Phone",
            "source": "LeadSource",
            "status": Dsl(f'if_({_true("IsConverted")}, "converted", {_map("Status", LEAD_STATUS)})'),
        },
    },
    key=("Id",),
    min_roles=2,
)

OPPORTUNITIES = Template(
    name="salesforce_opportunities",
    version=1,
    description="Salesforce opportunities: one row per deal",
    target="opportunity",
    parser=PARSER,
    stream="opportunities",
    roles=(
        _role("Id", required=True),
        _role("Name", required=True),
        _role("Amount"),
        _role("CloseDate"),
        _role("IsClosed"),
        _role("IsWon"),
    ),
    fields={
        "opportunity": {
            "code": "Id",
            "name": "Name",
            "currency": Dsl(CURRENCY),
            "amount_minor": Dsl(f'to_minor(cast(col("Amount"), decimal), {CURRENCY})'),
            "expected_close": Dsl('parse_date(col("CloseDate"), "%Y-%m-%d")'),
            "status": Dsl(f'if_({_true("IsWon")}, "won", if_({_true("IsClosed")}, "lost", "open"))'),
        },
    },
    key=("Id",),
    min_roles=2,
)

PRODUCTS = Template(
    name="salesforce_products",
    version=1,
    description="Salesforce products: one row per product",
    target="product",
    parser=PARSER,
    stream="products",
    roles=(
        _role("Id", required=True),
        _role("Name", required=True),
        _role("ProductCode"),
        _role("Family"),
        _role("IsActive"),
    ),
    fields={
        "product": {
            "code": Dsl('coalesce(col("ProductCode"), col("Id"))'),
            "name": "Name",
            "category": "Family",
            "is_active": Dsl(_true("IsActive")),
        },
    },
    key=("Id",),
    min_roles=2,
)

USERS = Template(
    name="salesforce_users",
    version=1,
    description="Salesforce users: one row per person who owns records",
    target="employee",
    parser=PARSER,
    stream="users",
    roles=(
        _role("Id", required=True),
        _role("Name", required=True),
        _role("Email"),
        _role("IsActive"),
    ),
    fields={
        "employee": {
            "employee_code": "Id",
            "full_name": "Name",
            "email": "Email",
            "status": Dsl(f'if_({_true("IsActive")}, "active", "left")'),
        },
    },
    key=("Id",),
    min_roles=2,
)

CASE_CHANNEL = {"Phone": "phone", "Email": "email", "Web": "web_form"}
CASE_PRIORITY = {"Low": "low", "Medium": "normal", "High": "high"}
CASE_STATUS = {"New": "new", "Working": "open", "Escalated": "open", "Closed": "closed"}

CASES = Template(
    name="salesforce_cases",
    version=1,
    description="Salesforce cases: one row per support case",
    target="ticket",
    parser=PARSER,
    stream="cases",
    roles=(
        _role("Id", required=True),
        _role("CreatedDate", required=True),
        _role("CaseNumber"),
        _role("Subject"),
        _role("Status"),
        _role("Priority"),
        _role("Origin"),
        _role("Type"),
        _role("IsClosed"),
        _role("ClosedDate"),
    ),
    fields={
        "ticket": {
            "number": Dsl('coalesce(col("CaseNumber"), col("Id"))'),
            "subject": "Subject",
            "channel": Dsl(_map("Origin", CASE_CHANNEL)),
            "category": "Type",
            "priority": Dsl(_map("Priority", CASE_PRIORITY)),
            "status": Dsl(f'if_({_true("IsClosed")}, "closed", {_map("Status", CASE_STATUS, "open")})'),
            "opened_at": Dsl(_at("CreatedDate")),
            "resolved_at": Dsl(_at("ClosedDate")),
        },
    },
    key=("Id",),
    min_roles=2,
)

TASK_STATUS = {"Not Started": "planned", "In Progress": "planned", "Waiting on someone else": "planned",
               "Deferred": "planned", "Completed": "done"}  # fmt: skip
TASK_KIND = {"Call": "call", "Email": "email", "Task": "task"}
CALL_DIRECTION = {"Inbound": "inbound", "Outbound": "outbound", "Internal": "internal"}

TASKS = Template(
    name="salesforce_tasks",
    version=1,
    description="Salesforce tasks: one row per task or logged call (from the Bulk API)",
    target="activity",
    parser=PARSER,
    stream="tasks",
    roles=(
        _role("Id", required=True),
        _role("CreatedDate", required=True),
        _role("Subject"),
        _role("Status"),
        _role("ActivityDate"),
        _role("TaskSubtype"),
        _role("CallType"),
    ),
    fields={
        "activity": {
            "kind": Dsl(_map("TaskSubtype", TASK_KIND, "task")),
            "subject": "Subject",
            # When it is due, else when it was written down.
            "occurred_at": Dsl(
                f'coalesce(parse_datetime(col("ActivityDate"), "%Y-%m-%d", "UTC"), {_at("CreatedDate")})'
            ),
            "direction": Dsl(_map("CallType", CALL_DIRECTION, "internal")),
            "status": Dsl(_map("Status", TASK_STATUS)),
        },
    },
    key=("Id",),
    min_roles=2,
)

EVENTS = Template(
    name="salesforce_events",
    version=1,
    description="Salesforce events: one row per calendar event or meeting (from the Bulk API)",
    target="activity",
    parser=PARSER,
    stream="events",
    roles=(
        _role("Id", required=True),
        _role("StartDateTime", required=True),
        _role("Subject"),
        _role("DurationInMinutes"),
    ),
    fields={
        "activity": {
            "kind": Dsl('"meeting"'),
            "subject": "Subject",
            "occurred_at": Dsl(_at("StartDateTime")),
            "duration_minutes": Dsl('cast(col("DurationInMinutes"), int)'),
        },
    },
    key=("Id",),
    min_roles=2,
)

TEMPLATES = (ACCOUNTS, CONTACTS, LEADS, OPPORTUNITIES, PRODUCTS, USERS, CASES, TASKS, EVENTS)
STREAMS = frozenset(t.stream for t in TEMPLATES)

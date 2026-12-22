"""Zoho CRM's streams (P4-T7c, ADR-0130): a template per stream the CBM has a place for, so a Zoho CRM sync maps with
no model (plan D9).

Each is bound to the connector (parser ``zoho_crm``) and to its stream, and reads the columns Bronze writes from Zoho's
records: a module's fields under their API names (only those the connector asks for), a lookup as ``<field>.name``
and ``<field>.id``. What the templates rely on:

* **Times** are ISO 8601 with the account's offset (``parse_datetime``); dates are ``YYYY-MM-DD``.
* **Money**: a deal's amount and a product's unit price are in the account's home currency, which DCS takes to be the
  organisation's books' currency (multi-currency accounts are a later version's: ADR-0130 §6).
* **Picklists** are Zoho's default values (a lead's status, an account's type, a deal's stage, a call's type), mapped
  to the CBM's words; a value an account added is ``other``. A deal's stage ``Closed Won`` is won, any ``Closed
  Lost`` lost, the rest open.
* **Phones**: ``Phone``, which the transform writes as E.164; a mobile number stays in ``attributes``.
* **Probability** is a percentage in Zoho and a fraction in the CBM; the DSL does no arithmetic, so it stays in
  ``attributes``, as do the links (an owner, a deal's account and contact, an activity's ``What_Id``): a spec writes
  references only to the records it creates.

Every stream has a template.
"""

from __future__ import annotations

from dcs_cbm.templates.format import CURRENCY, Dsl, Role, Template, normalise

PARSER = "zoho_crm"


def _role(name: str, *, required: bool = False) -> Role:
    """A Zoho CRM field, by its Bronze column's name."""
    return Role(name, (normalise(name),), required)


def _at(role: str) -> str:
    return f'parse_datetime(col("{role}"), "ISO 8601")'


def _map(role: str, pairs: dict[str, str], default: str = "other") -> str:
    written = ", ".join(f'"{k}": "{v}"' for k, v in pairs.items())
    return f'map_values(col("{role}"), {{{written}}}, "{default}")'


LEAD_STATUS = {
    "Not Contacted": "new",
    "Attempted to Contact": "contacted",
    "Contact in Future": "contacted",
    "Contacted": "contacted",
    "Pre-Qualified": "qualified",
    "Junk Lead": "lost",
    "Lost Lead": "lost",
    "Not Qualified": "lost",
}

LEADS = Template(
    name="zoho_crm_leads",
    version=1,
    description="Zoho CRM leads: one row per lead",
    target="lead",
    parser=PARSER,
    stream="leads",
    roles=(
        _role("id", required=True),
        _role("Full_Name", required=True),
        _role("Email"),
        _role("Phone"),
        _role("Company"),
        _role("Lead_Source"),
        _role("Lead_Status"),
    ),
    fields={
        "lead": {
            "code": "id",
            "full_name": "Full_Name",
            "email": "Email",
            "phone_e164": "Phone",
            "company_name": "Company",
            "source": "Lead_Source",
            "status": Dsl(_map("Lead_Status", LEAD_STATUS)),
        },
    },
    key=("id",),
    min_roles=2,
)

CONTACTS = Template(
    name="zoho_crm_contacts",
    version=1,
    description="Zoho CRM contacts: one row per person in the CRM",
    target="person",
    parser=PARSER,
    stream="contacts",
    roles=(
        _role("id", required=True),
        _role("Full_Name", required=True),
        _role("First_Name"),
        _role("Last_Name"),
        _role("Email"),
        _role("Phone"),
        _role("Title"),
    ),
    fields={
        "person": {
            "code": "id",
            "full_name": "Full_Name",
            "first_name": "First_Name",
            "last_name": "Last_Name",
            "email": "Email",
            "phone_e164": "Phone",
            "job_title": "Title",
        },
    },
    key=("id",),
    min_roles=2,
)

ACCOUNT_STAGE = {"Customer": "active", "Prospect": "prospect"}

ACCOUNTS = Template(
    name="zoho_crm_accounts",
    version=1,
    description="Zoho CRM accounts: one row per company in the CRM",
    target="party",
    parser=PARSER,
    stream="accounts",
    roles=(
        _role("id", required=True),
        _role("Account_Name", required=True),
        _role("Account_Type"),
        _role("Industry"),
        _role("Phone"),
        _role("Website"),
        _role("Created_Time"),
    ),
    fields={
        "party": {
            "name": "Account_Name",
            "code": "id",
            # An account is a business; Zoho's Vendor type is one the account buys from.
            "type": Dsl('if_(regex_match(col("Account_Type"), "^Vendor$"), "vendor", "b2b")'),
            "industry": "Industry",
            "lifecycle_stage": Dsl(_map("Account_Type", ACCOUNT_STAGE)),
            "phone_e164": "Phone",
            "website": "Website",
            "first_seen_at": Dsl(_at("Created_Time")),
        },
    },
    key=("id",),
    min_roles=2,
)

DEALS = Template(
    name="zoho_crm_deals",
    version=1,
    description="Zoho CRM deals: one row per deal",
    target="opportunity",
    parser=PARSER,
    stream="deals",
    roles=(
        _role("id", required=True),
        _role("Deal_Name", required=True),
        _role("Amount"),
        _role("Stage"),
        _role("Closing_Date"),
    ),
    fields={
        "opportunity": {
            "code": "id",
            "name": "Deal_Name",
            "currency": Dsl(CURRENCY),
            "amount_minor": Dsl(f'to_minor(cast(col("Amount"), decimal), {CURRENCY})'),
            "expected_close": Dsl('parse_date(col("Closing_Date"), "%Y-%m-%d")'),
            "status": Dsl(
                'if_(regex_match(col("Stage"), "^Closed Won$"), "won", '
                'if_(regex_match(col("Stage"), "^Closed Lost"), "lost", "open"))'
            ),
        },
    },
    key=("id",),
    min_roles=2,
)

PRODUCTS = Template(
    name="zoho_crm_products",
    version=1,
    description="Zoho CRM products: one row per product in the catalogue",
    target="product",
    parser=PARSER,
    stream="products",
    roles=(
        _role("id", required=True),
        _role("Product_Name", required=True),
        _role("Product_Code"),
        _role("Product_Category"),
        _role("Unit_Price"),
        _role("Product_Active"),
    ),
    fields={
        "product": {
            "code": Dsl('coalesce(col("Product_Code"), col("id"))'),
            "name": "Product_Name",
            "category": "Product_Category",
            "currency": Dsl(CURRENCY),
            "price_minor": Dsl(f'to_minor(cast(col("Unit_Price"), decimal), {CURRENCY})'),
            "is_active": Dsl('regex_match(col("Product_Active"), "^true$")'),
        },
    },
    key=("id",),
    min_roles=2,
)

TASK_STATUS = {
    "Not Started": "planned",
    "Deferred": "planned",
    "In Progress": "planned",
    "Waiting for input": "planned",
    "Completed": "done",
}

TASKS = Template(
    name="zoho_crm_tasks",
    version=1,
    description="Zoho CRM tasks: one row per task",
    target="activity",
    parser=PARSER,
    stream="tasks",
    roles=(
        _role("id", required=True),
        _role("Created_Time", required=True),
        _role("Subject"),
        _role("Status"),
        _role("Due_Date"),
        _role("Closed_Time"),
    ),
    fields={
        "activity": {
            "kind": Dsl('"task"'),
            "subject": "Subject",
            # When it was done, else when it is due, else when it was written down.
            "occurred_at": Dsl(
                f'coalesce({_at("Closed_Time")}, parse_datetime(col("Due_Date"), "%Y-%m-%d", "UTC"), '
                f"{_at('Created_Time')})"
            ),
            "status": Dsl(_map("Status", TASK_STATUS)),
        },
    },
    key=("id",),
    min_roles=2,
)

CALL_DIRECTION = {"Inbound": "inbound", "Missed": "inbound", "Outbound": "outbound"}

CALLS = Template(
    name="zoho_crm_calls",
    version=1,
    description="Zoho CRM calls: one row per logged call",
    target="activity",
    parser=PARSER,
    stream="calls",
    roles=(
        _role("id", required=True),
        _role("Call_Start_Time", required=True),
        _role("Subject"),
        _role("Call_Type"),
        _role("Call_Result"),
    ),
    fields={
        "activity": {
            "kind": Dsl('"call"'),
            "subject": "Subject",
            "occurred_at": Dsl(_at("Call_Start_Time")),
            "direction": Dsl(_map("Call_Type", CALL_DIRECTION, "internal")),
            "outcome": "Call_Result",
            "status": Dsl('"done"'),
        },
    },
    key=("id",),
    min_roles=2,
)

EVENTS = Template(
    name="zoho_crm_events",
    version=1,
    description="Zoho CRM meetings: one row per calendar event",
    target="activity",
    parser=PARSER,
    stream="events",
    roles=(
        _role("id", required=True),
        _role("Start_DateTime", required=True),
        _role("Event_Title"),
    ),
    fields={
        "activity": {
            "kind": Dsl('"meeting"'),
            "subject": "Event_Title",
            "occurred_at": Dsl(_at("Start_DateTime")),
        },
    },
    key=("id",),
    min_roles=2,
)

USER_STATUS = {"active": "active", "disabled": "left", "deleted": "left"}

USERS = Template(
    name="zoho_crm_users",
    version=1,
    description="Zoho CRM users: one row per person records are assigned to",
    target="employee",
    parser=PARSER,
    stream="users",
    roles=(
        _role("id", required=True),
        _role("full_name", required=True),
        _role("email"),
        _role("status"),
    ),
    fields={
        "employee": {
            "employee_code": "id",
            "full_name": "full_name",
            "email": "email",
            "status": Dsl(_map("status", USER_STATUS)),
        },
    },
    key=("id",),
    min_roles=2,
)

TEMPLATES = (LEADS, CONTACTS, ACCOUNTS, DEALS, PRODUCTS, TASKS, CALLS, EVENTS, USERS)
STREAMS = frozenset(t.stream for t in TEMPLATES)

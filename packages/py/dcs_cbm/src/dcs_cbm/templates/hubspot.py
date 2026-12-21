"""HubSpot's streams (P4-T7b, ADR-0124): a template per stream the CBM has a place for, so a HubSpot sync maps with
no model (plan D9).

Each is bound to the connector (parser ``hubspot``) and to its stream, and reads the columns Bronze writes from
HubSpot's records: a CRM object's properties are ``properties.<name>`` (only those the connector asks for), beside
``id``, ``createdAt`` and ``updatedAt``. What the templates rely on:

* **Every property is text**, as HubSpot writes it: numbers are ``cast``, booleans are ``"true"`` or ``"false"``, and
  times are ISO 8601 in UTC (``parse_datetime``). A deal's close date is the day it falls on in UTC.
* **Money**: a deal's amount is in its own currency (``deal_currency_code``), else the account's, which DCS takes to
  be the organisation's books' currency; a product's price and cost are in the account's.
* **Enumerations** are HubSpot's internal values (``salesqualifiedlead``, ``INBOUND``), mapped to the CBM's words;
  one HubSpot does not document is ``other``. A ticket's stage IDs are the default support pipeline's (1 new, 2
  waiting on the contact, 3 waiting on us, 4 closed); any ticket with a close date is closed.
* **Links** (an owner, a deal's pipeline and stage, a ticket's pipeline) stay in ``attributes`` with HubSpot's IDs:
  a spec writes references only to the records it creates (P7 links the rest). So do the properties the CBM has no
  field for (a contact's lead status, a call's duration in milliseconds: the DSL does no arithmetic). A deal's
  ``won_at`` and ``lost_at`` are left out: a value only for some rows would be null where the close date is
  set, which the dry run reads as a value that does not parse; its status and expected close say it.

No template: line items (a deal's products, which mean something only with the associations the connector does not
read yet) and the child tables, a pipeline's ``stages`` and an owner's ``teams``, whose rows name their parent by row
number; the rules and the reviewer map them.
"""

from __future__ import annotations

from dcs_cbm.templates.format import CURRENCY, Dsl, Role, Template, normalise

PARSER = "hubspot"


def _role(name: str, *, required: bool = False) -> Role:
    """A HubSpot field, by its Bronze column's name."""
    return Role(name, (normalise(name),), required)


def _p(name: str) -> str:
    """A CRM object's property, as Bronze names its column."""
    return f"properties.{name}"


def _at(role: str) -> str:
    return f'parse_datetime(col("{role}"), "ISO 8601")'


def _true(role: str) -> str:
    return f'regex_match(col("{role}"), "^true$")'


def _map(role: str, pairs: dict[str, str], default: str = "other") -> str:
    written = ", ".join(f'"{k}": "{v}"' for k, v in pairs.items())
    return f'map_values(col("{role}"), {{{written}}}, "{default}")'


def _activity(stream: str, kind: str, roles: tuple[Role, ...], fields: dict[str, str | Dsl]) -> Template:
    """An engagement: a call, e-mail, meeting, note or task, one row each."""
    return Template(
        name=f"hubspot_{stream}",
        version=1,
        description=f"HubSpot {stream}: one row per logged {kind}",
        target="activity",
        parser=PARSER,
        stream=stream,
        roles=(_role("id", required=True), _role(_p("hs_timestamp"), required=True), *roles),
        fields={
            "activity": {
                "kind": Dsl(f'"{kind}"'),
                "occurred_at": Dsl(_at(_p("hs_timestamp"))),
                **fields,
            }
        },
        key=("id",),
        min_roles=2,
    )


CONTACTS = Template(
    name="hubspot_contacts",
    version=1,
    description="HubSpot contacts: one row per person in the CRM",
    target="person",
    parser=PARSER,
    stream="contacts",
    roles=(
        _role("id", required=True),
        _role(_p("firstname")),
        _role(_p("lastname")),
        _role(_p("email")),
        _role(_p("phone")),
        _role(_p("jobtitle")),
    ),
    fields={
        "person": {
            "code": "id",
            "first_name": _p("firstname"),
            "last_name": _p("lastname"),
            "full_name": Dsl(f'trim(concat(col("{_p("firstname")}"), " ", col("{_p("lastname")}")))'),
            "email": _p("email"),
            "phone_e164": _p("phone"),
            "job_title": _p("jobtitle"),
        },
    },
    key=("id",),
    min_roles=2,
)

LIFECYCLE = {
    "subscriber": "prospect",
    "lead": "prospect",
    "marketingqualifiedlead": "prospect",
    "salesqualifiedlead": "prospect",
    "opportunity": "prospect",
    "customer": "active",
    "evangelist": "active",
}

COMPANIES = Template(
    name="hubspot_companies",
    version=1,
    description="HubSpot companies: one row per company in the CRM",
    target="party",
    parser=PARSER,
    stream="companies",
    roles=(
        _role("id", required=True),
        _role(_p("name"), required=True),
        _role(_p("type")),
        _role(_p("industry")),
        _role(_p("lifecyclestage")),
        _role(_p("phone")),
        _role(_p("website")),
        _role("createdAt"),
    ),
    fields={
        "party": {
            "name": _p("name"),
            "code": "id",
            # A company is a business; HubSpot's VENDOR is one the account buys from.
            "type": Dsl(f'if_(regex_match(col("{_p("type")}"), "^VENDOR$"), "vendor", "b2b")'),
            "industry": _p("industry"),
            "lifecycle_stage": Dsl(_map(_p("lifecyclestage"), LIFECYCLE)),
            "phone_e164": _p("phone"),
            "website": _p("website"),
            "first_seen_at": Dsl(_at("createdAt")),
        },
    },
    key=("id",),
    min_roles=2,
)

_DEAL_CURRENCY = f'coalesce(upper(trim(col("{_p("deal_currency_code")}"))), {CURRENCY})'
_WON, _CLOSED = _true(_p("hs_is_closed_won")), _true(_p("hs_is_closed"))
_CLOSE = _at(_p("closedate"))

DEALS = Template(
    name="hubspot_deals",
    version=1,
    description="HubSpot deals: one row per deal, in any pipeline",
    target="opportunity",
    parser=PARSER,
    stream="deals",
    roles=(
        _role("id", required=True),
        _role(_p("dealname"), required=True),
        _role(_p("amount")),
        _role(_p("deal_currency_code")),
        _role(_p("closedate")),
        _role(_p("hs_is_closed")),
        _role(_p("hs_is_closed_won")),
        _role(_p("hs_deal_stage_probability")),
        _role(_p("closed_lost_reason")),
    ),
    fields={
        "opportunity": {
            "code": "id",
            "name": _p("dealname"),
            "currency": Dsl(_DEAL_CURRENCY),
            "amount_minor": Dsl(f'to_minor(cast(col("{_p("amount")}"), decimal), {_DEAL_CURRENCY})'),
            "probability": Dsl(f'cast(col("{_p("hs_deal_stage_probability")}"), decimal)'),
            "expected_close": Dsl(f'local_date({_CLOSE}, "UTC")'),
            "status": Dsl(f'if_({_WON}, "won", if_({_CLOSED}, "lost", "open"))'),
            "lost_reason": _p("closed_lost_reason"),
        },
    },
    key=("id",),
    min_roles=2,
)

PIPELINES = Template(
    name="hubspot_pipelines",
    version=1,
    description="HubSpot deal pipelines: one row per pipeline (its stages are a child table)",
    target="pipeline",
    parser=PARSER,
    stream="pipelines",
    roles=(_role("id", required=True), _role("label", required=True)),
    fields={"pipeline": {"name": "label", "code": "id"}},
    key=("id",),
    min_roles=2,
)

OWNERS = Template(
    name="hubspot_owners",
    version=1,
    description="HubSpot owners: one row per person records are assigned to (their teams are a child table)",
    target="employee",
    parser=PARSER,
    stream="owners",
    roles=(
        _role("id", required=True),
        _role("email"),
        _role("firstName"),
        _role("lastName"),
    ),
    fields={
        "employee": {
            "employee_code": "id",
            "full_name": Dsl('trim(concat(col("firstName"), " ", col("lastName")))'),
            "email": "email",
        },
    },
    key=("id",),
    min_roles=2,
)

PRODUCT_KIND = {"inventory": "goods", "non_inventory": "goods", "service": "service"}

PRODUCTS = Template(
    name="hubspot_products",
    version=1,
    description="HubSpot products: one row per product in the library",
    target="product",
    parser=PARSER,
    stream="products",
    roles=(
        _role("id", required=True),
        _role(_p("name"), required=True),
        _role(_p("hs_sku")),
        _role(_p("hs_product_type")),
        _role(_p("price")),
        _role(_p("hs_cost_of_goods_sold")),
    ),
    fields={
        "product": {
            "code": _p("hs_sku"),
            "name": _p("name"),
            "kind": Dsl(_map(_p("hs_product_type"), PRODUCT_KIND)),
            "currency": Dsl(CURRENCY),
            "price_minor": Dsl(f'to_minor(cast(col("{_p("price")}"), decimal), {CURRENCY})'),
            "cost_minor": Dsl(f'to_minor(cast(col("{_p("hs_cost_of_goods_sold")}"), decimal), {CURRENCY})'),
        },
    },
    key=("id",),
    min_roles=2,
)

TICKET_CHANNEL = {"EMAIL": "email", "CHAT": "chat", "PHONE": "phone", "FORM": "web_form"}
TICKET_PRIORITY = {"LOW": "low", "MEDIUM": "normal", "HIGH": "high", "URGENT": "urgent"}
TICKET_STAGE = {"1": "new", "2": "pending", "3": "open", "4": "closed"}  # the default support pipeline's

TICKETS = Template(
    name="hubspot_tickets",
    version=1,
    description="HubSpot tickets: one row per support ticket",
    target="ticket",
    parser=PARSER,
    stream="tickets",
    roles=(
        _role("id", required=True),
        _role("createdAt", required=True),
        _role(_p("subject")),
        _role(_p("source_type")),
        _role(_p("hs_ticket_category")),
        _role(_p("hs_ticket_priority")),
        _role(_p("hs_pipeline_stage")),
        _role(_p("closed_date")),
        _role(_p("hs_first_agent_message_sent_at")),
    ),
    fields={
        "ticket": {
            "number": "id",
            "subject": _p("subject"),
            "channel": Dsl(_map(_p("source_type"), TICKET_CHANNEL)),
            "category": _p("hs_ticket_category"),
            "priority": Dsl(_map(_p("hs_ticket_priority"), TICKET_PRIORITY)),
            "status": Dsl(
                f'if_(is_null(col("{_p("closed_date")}")), {_map(_p("hs_pipeline_stage"), TICKET_STAGE, "open")}, '
                '"closed")'
            ),
            "opened_at": Dsl(_at("createdAt")),
            "first_response_at": Dsl(_at(_p("hs_first_agent_message_sent_at"))),
            "resolved_at": Dsl(_at(_p("closed_date"))),
        },
    },
    key=("id",),
    min_roles=2,
)

DIRECTION = {"INBOUND": "inbound", "OUTBOUND": "outbound"}
CALL_STATUS = {
    "COMPLETED": "done",
    "BUSY": "done",
    "NO_ANSWER": "done",
    "FAILED": "done",
    "CANCELED": "cancelled",
    "QUEUED": "planned",
    "CONNECTING": "planned",
    "RINGING": "planned",
}
EMAIL_DIRECTION = {"EMAIL": "outbound", "FORWARDED_EMAIL": "outbound", "INCOMING_EMAIL": "inbound"}
MEETING_STATUS = {
    "SCHEDULED": "planned",
    "RESCHEDULED": "planned",
    "COMPLETED": "done",
    "CANCELED": "cancelled",
}
TASK_STATUS = {
    "NOT_STARTED": "planned",
    "IN_PROGRESS": "planned",
    "WAITING": "planned",
    "DEFERRED": "planned",
    "COMPLETED": "done",
}

CALLS = _activity(
    "calls",
    "call",
    (_role(_p("hs_call_title")), _role(_p("hs_call_direction")), _role(_p("hs_call_status"))),
    {
        "subject": _p("hs_call_title"),
        "direction": Dsl(_map(_p("hs_call_direction"), DIRECTION, "internal")),
        "outcome": _p("hs_call_status"),
        "status": Dsl(_map(_p("hs_call_status"), CALL_STATUS)),
    },
)
EMAILS = _activity(
    "emails",
    "email",
    (_role(_p("hs_email_subject")), _role(_p("hs_email_direction")), _role(_p("hs_email_status"))),
    {
        "subject": _p("hs_email_subject"),
        "direction": Dsl(_map(_p("hs_email_direction"), EMAIL_DIRECTION, "outbound")),
        "outcome": _p("hs_email_status"),
        "status": Dsl('"done"'),
    },
)
MEETINGS = _activity(
    "meetings",
    "meeting",
    (_role(_p("hs_meeting_title")), _role(_p("hs_meeting_start_time")), _role(_p("hs_meeting_outcome"))),
    {
        "subject": _p("hs_meeting_title"),
        "occurred_at": Dsl(f"coalesce({_at(_p('hs_meeting_start_time'))}, {_at(_p('hs_timestamp'))})"),
        "outcome": _p("hs_meeting_outcome"),
        "status": Dsl(_map(_p("hs_meeting_outcome"), MEETING_STATUS)),
    },
)
NOTES = _activity("notes", "note", (), {"status": Dsl('"done"')})
TASKS = _activity(
    "tasks",
    "task",
    (_role(_p("hs_task_subject")), _role(_p("hs_task_status"))),
    {
        "subject": _p("hs_task_subject"),
        "status": Dsl(_map(_p("hs_task_status"), TASK_STATUS)),
    },
)

TEMPLATES = (
    CONTACTS, COMPANIES, DEALS, PIPELINES, OWNERS, PRODUCTS, TICKETS, CALLS, EMAILS, MEETINGS, NOTES, TASKS,
)  # fmt: skip
STREAMS = frozenset(t.stream for t in TEMPLATES)

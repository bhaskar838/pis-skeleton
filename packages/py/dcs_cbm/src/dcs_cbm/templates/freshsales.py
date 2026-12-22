"""Freshsales' streams (P4-T7d, ADR-0131): a template per stream, so a Freshsales sync maps with no model (plan D9).

Each is bound to the connector (parser ``freshsales``) and to its stream, and reads the columns Bronze writes from the
API's records. What the templates rely on:

* **Times** are ISO 8601 with the account's offset (``parse_datetime``); dates are ``YYYY-MM-DD``.
* **Money**: a deal's amount is in the account's base currency (its ``currency_id`` names another only in a
  multi-currency account, a later version's), which DCS takes to be the books'.
* **Ids, not words**: a deal's stage and pipeline, a sales activity's type and outcome, an account's industry are IDs
  of the account's own settings; they stay in ``attributes`` (a deal's status with them), as do owners.

No template: a contact's ``emails``, a child table; the rules and the reviewer map it.
"""

from __future__ import annotations

from dcs_cbm.templates.format import CURRENCY, Dsl, Role, Template, normalise

PARSER = "freshsales"


def _role(name: str, *, required: bool = False) -> Role:
    """A Freshsales field, by its Bronze column's name."""
    return Role(name, (normalise(name),), required)


def _at(role: str) -> str:
    return f'parse_datetime(col("{role}"), "ISO 8601")'


CONTACTS = Template(
    name="freshsales_contacts",
    version=1,
    description="Freshsales contacts: one row per person in the CRM",
    target="person",
    parser=PARSER,
    stream="contacts",
    roles=(
        _role("id", required=True),
        _role("display_name", required=True),
        _role("first_name"),
        _role("last_name"),
        _role("email"),
        _role("mobile_number"),
        _role("job_title"),
    ),
    fields={
        "person": {
            "code": "id",
            "full_name": "display_name",
            "first_name": "first_name",
            "last_name": "last_name",
            "email": "email",
            "phone_e164": "mobile_number",
            "job_title": "job_title",
        },
    },
    key=("id",),
    min_roles=2,
)

SALES_ACCOUNTS = Template(
    name="freshsales_sales_accounts",
    version=1,
    description="Freshsales accounts: one row per company",
    target="party",
    parser=PARSER,
    stream="sales accounts",
    roles=(
        _role("id", required=True),
        _role("name", required=True),
        _role("phone"),
        _role("website"),
        _role("created_at"),
    ),
    fields={
        "party": {
            "name": "name",
            "code": "id",
            "type": Dsl('"b2b"'),
            "phone_e164": "phone",
            "website": "website",
            "first_seen_at": Dsl(_at("created_at")),
        },
    },
    key=("id",),
    min_roles=2,
)

DEALS = Template(
    name="freshsales_deals",
    version=1,
    description="Freshsales deals: one row per deal",
    target="opportunity",
    parser=PARSER,
    stream="deals",
    roles=(
        _role("id", required=True),
        _role("name", required=True),
        _role("amount"),
        _role("expected_close"),
    ),
    fields={
        "opportunity": {
            "code": "id",
            "name": "name",
            "currency": Dsl(CURRENCY),
            "amount_minor": Dsl(f'to_minor(cast(col("amount"), decimal), {CURRENCY})'),
            "expected_close": Dsl('parse_date(col("expected_close"), "%Y-%m-%d")'),
        },
    },
    key=("id",),
    min_roles=2,
)

SALES_ACTIVITIES = Template(
    name="freshsales_sales_activities",
    version=1,
    description="Freshsales sales activities: one row per call, meeting or visit logged",
    target="activity",
    parser=PARSER,
    stream="sales activities",
    roles=(
        _role("id", required=True),
        _role("start_date", required=True),
        _role("title"),
    ),
    fields={
        "activity": {
            "kind": Dsl('"other"'),  # the type is an ID of the account's own list
            "subject": "title",
            "occurred_at": Dsl(_at("start_date")),
        },
    },
    key=("id",),
    min_roles=2,
)

TEMPLATES = (CONTACTS, SALES_ACCOUNTS, DEALS, SALES_ACTIVITIES)
STREAMS = frozenset(t.stream for t in TEMPLATES)

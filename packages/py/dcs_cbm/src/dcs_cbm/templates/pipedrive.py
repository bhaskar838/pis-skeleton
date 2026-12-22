"""Pipedrive's streams (P4-T7c, ADR-0130): a template per stream the CBM has a place for, so a Pipedrive sync maps with
no model (plan D9).

Each is bound to the connector (parser ``pipedrive``) and to its stream, and reads the columns Bronze writes from API
v2's records (users from v1's). What the templates rely on:

* **Times** are ISO 8601 in UTC (``parse_datetime``); dates are ``YYYY-MM-DD``.
* **Money**: a deal's value is in its own currency (``currency``, upper-cased), else the books'.
* **Enumerations**: a deal's status (``open``, ``won``, ``lost``, ``deleted``: abandoned), an activity's type (the
  default ones; another is ``other``) and whether it is done.
* **Probability** is a percentage in Pipedrive and a fraction in the CBM; the DSL does no arithmetic, so it stays in
  ``attributes``, as do the links (owners, a deal's person, organization, pipeline and stage): a spec writes
  references only to the records it creates.

No template: the child tables, a person's ``emails`` and ``phones`` and a product's ``prices``, whose rows name their
parent by row number; the rules and the reviewer map them.
"""

from __future__ import annotations

from dcs_cbm.templates.format import CURRENCY, Dsl, Role, Template, normalise

PARSER = "pipedrive"


def _role(name: str, *, required: bool = False) -> Role:
    """A Pipedrive field, by its Bronze column's name."""
    return Role(name, (normalise(name),), required)


def _at(role: str) -> str:
    return f'parse_datetime(col("{role}"), "ISO 8601")'


def _map(role: str, pairs: dict[str, str], default: str = "other") -> str:
    written = ", ".join(f'"{k}": "{v}"' for k, v in pairs.items())
    return f'map_values(col("{role}"), {{{written}}}, "{default}")'


_CURRENCY = f'coalesce(upper(trim(col("currency"))), {CURRENCY})'

DEALS = Template(
    name="pipedrive_deals",
    version=1,
    description="Pipedrive deals: one row per deal, in any pipeline",
    target="opportunity",
    parser=PARSER,
    stream="deals",
    roles=(
        _role("id", required=True),
        _role("title", required=True),
        _role("value"),
        _role("currency"),
        _role("status"),
        _role("expected_close_date"),
        _role("lost_reason"),
    ),
    fields={
        "opportunity": {
            "code": "id",
            "name": "title",
            "currency": Dsl(_CURRENCY),
            "amount_minor": Dsl(f'to_minor(cast(col("value"), decimal), {_CURRENCY})'),
            "expected_close": Dsl('parse_date(col("expected_close_date"), "%Y-%m-%d")'),
            "status": Dsl(
                _map("status", {"open": "open", "won": "won", "lost": "lost", "deleted": "abandoned"}, "open")
            ),
            "lost_reason": "lost_reason",
        },
    },
    key=("id",),
    min_roles=2,
)

PERSONS = Template(
    name="pipedrive_persons",
    version=1,
    description="Pipedrive people: one row per person (their e-mails and phones are child tables)",
    target="person",
    parser=PARSER,
    stream="persons",
    roles=(
        _role("id", required=True),
        _role("name", required=True),
        _role("first_name"),
        _role("last_name"),
    ),
    fields={
        "person": {
            "code": "id",
            "full_name": "name",
            "first_name": "first_name",
            "last_name": "last_name",
        },
    },
    key=("id",),
    min_roles=2,
)

ORGANIZATIONS = Template(
    name="pipedrive_organizations",
    version=1,
    description="Pipedrive organizations: one row per company",
    target="party",
    parser=PARSER,
    stream="organizations",
    roles=(
        _role("id", required=True),
        _role("name", required=True),
        _role("add_time"),
    ),
    fields={
        "party": {
            "name": "name",
            "code": "id",
            "type": Dsl('"b2b"'),
            "first_seen_at": Dsl(_at("add_time")),
        },
    },
    key=("id",),
    min_roles=2,
)

ACTIVITY_KIND = {"call": "call", "meeting": "meeting", "lunch": "meeting", "task": "task", "deadline": "task",
                 "email": "email"}  # fmt: skip

ACTIVITIES = Template(
    name="pipedrive_activities",
    version=1,
    description="Pipedrive activities: one row per call, meeting, task or e-mail",
    target="activity",
    parser=PARSER,
    stream="activities",
    roles=(
        _role("id", required=True),
        _role("add_time", required=True),
        _role("type"),
        _role("subject"),
        _role("done"),
        _role("due_date"),
        _role("marked_as_done_time"),
    ),
    fields={
        "activity": {
            "kind": Dsl(_map("type", ACTIVITY_KIND)),
            "subject": "subject",
            # When it was done, else when it is due, else when it was written down.
            "occurred_at": Dsl(
                f'coalesce({_at("marked_as_done_time")}, parse_datetime(col("due_date"), "%Y-%m-%d", "UTC"), '
                f"{_at('add_time')})"
            ),
            "status": Dsl('if_(regex_match(col("done"), "^true$"), "done", "planned")'),
        },
    },
    key=("id",),
    min_roles=2,
)

PRODUCTS = Template(
    name="pipedrive_products",
    version=1,
    description="Pipedrive products: one row per product (its prices are a child table)",
    target="product",
    parser=PARSER,
    stream="products",
    roles=(
        _role("id", required=True),
        _role("name", required=True),
        _role("code"),
        _role("unit"),
        _role("tax"),
        _role("is_deleted"),
    ),
    fields={
        "product": {
            "code": Dsl('coalesce(col("code"), col("id"))'),
            "name": "name",
            "unit": "unit",
            "tax_rate": Dsl('cast(col("tax"), decimal)'),
            "is_active": Dsl('regex_match(col("is_deleted"), "^false$")'),
        },
    },
    key=("id",),
    min_roles=2,
)

PIPELINES = Template(
    name="pipedrive_pipelines",
    version=1,
    description="Pipedrive pipelines: one row per deal pipeline",
    target="pipeline",
    parser=PARSER,
    stream="pipelines",
    roles=(_role("id", required=True), _role("name", required=True)),
    fields={"pipeline": {"name": "name", "code": "id"}},
    key=("id",),
    min_roles=2,
)

STAGES = Template(
    name="pipedrive_stages",
    version=1,
    description="Pipedrive stages: one row per stage of a pipeline, in its order",
    target="pipeline_stage",
    parser=PARSER,
    stream="stages",
    roles=(_role("id", required=True), _role("name", required=True), _role("order_nr")),
    fields={"pipeline_stage": {"name": "name", "code": "id", "position": Dsl('cast(col("order_nr"), int)')}},
    key=("id",),
    min_roles=2,
)

USERS = Template(
    name="pipedrive_users",
    version=1,
    description="Pipedrive users: one row per person who owns deals and activities",
    target="employee",
    parser=PARSER,
    stream="users",
    roles=(
        _role("id", required=True),
        _role("name", required=True),
        _role("email"),
        _role("active_flag"),
    ),
    fields={
        "employee": {
            "employee_code": "id",
            "full_name": "name",
            "email": "email",
            "status": Dsl('if_(regex_match(col("active_flag"), "^true$"), "active", "left")'),
        },
    },
    key=("id",),
    min_roles=2,
)

TEMPLATES = (DEALS, PERSONS, ORGANIZATIONS, ACTIVITIES, PRODUCTS, PIPELINES, STAGES, USERS)
STREAMS = frozenset(t.stream for t in TEMPLATES)

"""LeadSquared's streams (P4-T7d, ADR-0131): a template per stream, so a LeadSquared sync maps with no model (plan D9).

Each is bound to the connector (parser ``leadsquared``) and to its stream, and reads the columns Bronze writes: a lead's
attributes by their names (the connector turns its ``{Attribute, Value}`` pairs into an object), an activity's and a
user's fields. What the templates rely on:

* **Times** are UTC as ``YYYY-MM-DD HH:MM:SS`` (``parse_datetime`` with that format).
* **A lead's stage** is one of LeadSquared's default stages (``Prospect``, ``Opportunity``, ``Customer``,
  ``Invalid``), mapped to the CBM's words; a stage an account added is ``other``.
* **A user** is active when ``StatusCode`` is 0.
* Owners and the lead an activity is posted on stay in ``attributes``: a spec writes references only to the records
  it creates.

No template: an activity's ``Data`` and ``Fields``, child tables; the rules and the reviewer map them.
"""

from __future__ import annotations

from dcs_cbm.templates.format import Dsl, Role, Template, normalise

PARSER = "leadsquared"
FORMAT = "%Y-%m-%d %H:%M:%S"


def _role(name: str, *, required: bool = False) -> Role:
    """A LeadSquared field, by its Bronze column's name."""
    return Role(name, (normalise(name),), required)


def _name(first: str, last: str) -> Dsl:
    return Dsl(f'trim(concat(coalesce(col("{first}"), ""), " ", coalesce(col("{last}"), "")))')


STAGE = {"Prospect": "new", "Opportunity": "qualified", "Customer": "converted", "Invalid": "lost"}

LEADS = Template(
    name="leadsquared_leads",
    version=1,
    description="LeadSquared leads: one row per lead",
    target="lead",
    parser=PARSER,
    stream="leads",
    roles=(
        _role("ProspectID", required=True),
        _role("LastName", required=True),
        _role("FirstName"),
        _role("EmailAddress"),
        _role("Phone"),
        _role("Company"),
        _role("Source"),
        _role("ProspectStage"),
    ),
    fields={
        "lead": {
            "code": "ProspectID",
            "full_name": _name("FirstName", "LastName"),
            "email": "EmailAddress",
            "phone_e164": "Phone",
            "company_name": "Company",
            "source": "Source",
            "status": Dsl(
                'map_values(col("ProspectStage"), {'
                + ", ".join(f'"{k}": "{v}"' for k, v in STAGE.items())
                + '}, "other")'
            ),
        },
    },
    key=("ProspectID",),
    min_roles=2,
)

ACTIVITIES = Template(
    name="leadsquared_activities",
    version=1,
    description="LeadSquared activities: one row per activity posted on a lead",
    target="activity",
    parser=PARSER,
    stream="activities",
    roles=(
        _role("Id", required=True),
        _role("CreatedOn", required=True),
        _role("EventName"),
    ),
    fields={
        "activity": {
            "kind": Dsl('"other"'),  # an event of the account's own list, named by EventName
            "subject": "EventName",
            "occurred_at": Dsl(f'parse_datetime(col("CreatedOn"), "{FORMAT}", "UTC")'),
        },
    },
    key=("Id",),
    min_roles=2,
)

USERS = Template(
    name="leadsquared_users",
    version=1,
    description="LeadSquared users: one row per person who owns leads",
    target="employee",
    parser=PARSER,
    stream="users",
    roles=(
        _role("ID", required=True),
        _role("LastName", required=True),
        _role("FirstName"),
        _role("EmailAddress"),
        _role("StatusCode"),
    ),
    fields={
        "employee": {
            "employee_code": "ID",
            "full_name": _name("FirstName", "LastName"),
            "email": "EmailAddress",
            "status": Dsl('if_(regex_match(col("StatusCode"), "^0$"), "active", "left")'),
        },
    },
    key=("ID",),
    min_roles=2,
)

TEMPLATES = (LEADS, ACTIVITIES, USERS)
STREAMS = frozenset(t.stream for t in TEMPLATES)

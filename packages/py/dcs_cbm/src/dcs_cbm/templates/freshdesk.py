"""Freshdesk's stream (P4-T7m, ADR-0143): its tickets map with no model (plan D9).

Bound to the connector (parser ``freshdesk``) and the ``tickets`` stream, the template reads the columns Bronze writes
from the API's tickets. What it relies on:

* **Codes as numbers**: status 2 open, 3 pending, 4 resolved (solved), 5 closed, a helpdesk's own statuses other;
  priority 1 low, 2 medium (normal), 3 high, 4 urgent; source 1 e-mail, 2 portal and 9 feedback widget (web forms),
  3 phone, 7 chat, 10 outbound e-mail.
* **Times** RFC 3339 in UTC; a ticket is opened when created. Its type is the category; the requester, agent and group
  stay in ``attributes``.
"""

from __future__ import annotations

from dcs_cbm.templates.format import Dsl, Role, Template, normalise

PARSER = "freshdesk"


def _role(name: str, *, required: bool = False) -> Role:
    """A Freshdesk field, by its Bronze column's name."""
    return Role(name, (normalise(name),), required)


def _code(role: str, pairs: dict[str, str]) -> Dsl:
    written = ", ".join(f'"{k}": "{v}"' for k, v in pairs.items())
    return Dsl(f'map_values(cast(col("{role}"), text), {{{written}}}, "other")')


TICKETS = Template(
    name="freshdesk_tickets",
    version=1,
    description="Freshdesk tickets: one row per ticket",
    target="ticket",
    parser=PARSER,
    stream="tickets",
    roles=(
        _role("id", required=True),
        _role("created_at", required=True),
        _role("status", required=True),
        _role("subject"),
        _role("priority"),
        _role("source"),
        _role("type"),
    ),
    fields={
        "ticket": {
            "number": Dsl('cast(col("id"), text)'),
            "subject": "subject",
            "channel": _code(
                "source",
                {"1": "email", "2": "web_form", "3": "phone", "7": "chat", "9": "web_form", "10": "email"},
            ),
            "category": "type",
            "priority": _code("priority", {"1": "low", "2": "normal", "3": "high", "4": "urgent"}),
            "status": _code("status", {"2": "open", "3": "pending", "4": "solved", "5": "closed"}),
            "opened_at": Dsl('parse_datetime(col("created_at"), "ISO 8601")'),
        },
    },
    key=("id",),
    min_roles=3,
)

TEMPLATES = (TICKETS,)
STREAMS = frozenset(t.stream for t in TEMPLATES)

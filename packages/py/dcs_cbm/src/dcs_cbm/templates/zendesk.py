"""Zendesk's stream (P4-T7m, ADR-0143): its tickets map with no model (plan D9).

Bound to the connector (parser ``zendesk``) and the ``tickets`` stream, the template reads the columns Bronze writes
from the incremental export's tickets. What it relies on:

* **Statuses** ``new``, ``open``, ``pending``, ``hold`` (on hold), ``solved``, ``closed``; ``deleted`` and the rest
  other. **Priorities** ``low``, ``normal``, ``high``, ``urgent``, or none.
* **Channels** (``via.channel``): ``email``, ``web`` (a web form), ``voice`` (phone), ``chat`` and messaging,
  ``sms``, ``whatsapp``; the rest (an API, a rule) other.
* **Times** RFC 3339 in UTC; a ticket is opened when created. Its type (question, incident, problem, task) is the
  category; the requester, assignee, organisation and group stay in ``attributes``.
"""

from __future__ import annotations

from dcs_cbm.templates.format import Dsl, Role, Template, normalise

PARSER = "zendesk"


def _role(name: str, *, required: bool = False) -> Role:
    """A Zendesk field, by its Bronze column's name."""
    return Role(name, (normalise(name),), required)


def _map(role: str, pairs: dict[str, str]) -> Dsl:
    written = ", ".join(f'"{k}": "{v}"' for k, v in pairs.items())
    return Dsl(f'map_values(col("{role}"), {{{written}}}, "other")')


TICKETS = Template(
    name="zendesk_tickets",
    version=1,
    description="Zendesk tickets: one row per ticket",
    target="ticket",
    parser=PARSER,
    stream="tickets",
    roles=(
        _role("id", required=True),
        _role("created_at", required=True),
        _role("status", required=True),
        _role("subject"),
        _role("priority"),
        _role("via.channel"),
        _role("type"),
    ),
    fields={
        "ticket": {
            "number": Dsl('cast(col("id"), text)'),
            "subject": "subject",
            "channel": _map(
                "via.channel",
                {
                    "email": "email",
                    "web": "web_form",
                    "voice": "phone",
                    "chat": "chat",
                    "native_messaging": "chat",
                    "sms": "sms",
                    "whatsapp": "whatsapp",
                },
            ),
            "category": "type",
            "priority": _map(
                "priority", {"low": "low", "normal": "normal", "high": "high", "urgent": "urgent"}
            ),
            "status": _map(
                "status",
                {
                    "new": "new",
                    "open": "open",
                    "pending": "pending",
                    "hold": "on_hold",
                    "solved": "solved",
                    "closed": "closed",
                },
            ),
            "opened_at": Dsl('parse_datetime(col("created_at"), "ISO 8601")'),
        },
    },
    key=("id",),
    min_roles=3,
)

TEMPLATES = (TICKETS,)
STREAMS = frozenset(t.stream for t in TEMPLATES)

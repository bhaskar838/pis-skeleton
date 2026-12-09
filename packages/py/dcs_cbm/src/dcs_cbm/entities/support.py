"""Support domain (SPEC §6.3): tickets, what happened on them, and customers' satisfaction scores."""

from __future__ import annotations

import datetime as dt
from typing import Annotated, Literal
from uuid import UUID

from dcs_cbm import model as m
from dcs_cbm.model import CoreEntity, Domain, EntityKind, Pii

CHANNELS = Literal["email", "phone", "chat", "whatsapp", "sms", "social", "web_form", "in_person", "other"]


@m.entity(
    "ticket",
    domain=Domain.SUPPORT,
    kind=EntityKind.DIMENSION,
    label="Ticket",
    description="A support request or complaint: who raised it, how urgent, and how fast it was answered and solved.",
    synonyms=("ticket", "tickets", "complaint", "issue", "issues", "case", "support request", "grievance"),
)
class Ticket(CoreEntity):
    number: Annotated[
        str | None,
        m.text(
            "The ticket's number.", synonyms=("ticket id", "ticket no", "issue key", "case no"), needed=True
        ),
    ] = None
    subject: Annotated[
        str | None, m.text("Its subject.", synonyms=("subject", "summary", "title"), pii=Pii.PII)
    ] = None
    party_id: Annotated[UUID | None, m.ref("party", "The customer.", needed=True)] = None
    person_id: Annotated[
        UUID | None, m.ref("person", "Who raised it.", synonyms=("requester", "reporter", "raised by"))
    ] = None
    channel: Annotated[
        CHANNELS | None, m.enum("Where it came in.", synonyms=("channel", "source", "via"), needed=True)
    ] = None
    category: Annotated[
        str | None, m.text("Its category or type.", synonyms=("category", "type", "issue type", "topic"))
    ] = None
    priority: Annotated[
        Literal["low", "normal", "high", "urgent", "other"] | None,
        m.enum("How urgent.", synonyms=("priority", "severity"), needed=True),
    ] = None
    status: Annotated[
        Literal["new", "open", "pending", "on_hold", "solved", "closed", "other"] | None,
        m.enum("Where it stands.", synonyms=("status", "state"), needed=True),
    ] = None
    assignee_employee_id: Annotated[
        UUID | None, m.ref("employee", "Who works on it.", synonyms=("assignee", "agent", "assigned to"))
    ] = None
    opened_at: Annotated[
        dt.datetime | None,
        m.timestamp(
            "When it was raised.",
            synonyms=("created", "created at", "opened", "raised on"),
            needed=True,
            required=True,
        ),
    ] = None
    first_response_at: Annotated[
        dt.datetime | None,
        m.timestamp("First reply.", synonyms=("first response", "first reply at"), needed=True),
    ] = None
    resolved_at: Annotated[
        dt.datetime | None,
        m.timestamp("When it was solved.", synonyms=("resolved", "solved at", "closed at"), needed=True),
    ] = None


@m.entity(
    "ticket_event",
    domain=Domain.SUPPORT,
    kind=EntityKind.FACT,
    label="Ticket event",
    description="Something that happened on a ticket: a reply, an assignment, a status change.",
    synonyms=("ticket event", "ticket history", "ticket activity", "audit"),
)
class TicketEvent(CoreEntity):
    ticket_id: Annotated[UUID | None, m.ref("ticket", "The ticket.", needed=True, required=True)] = None
    event_type: Annotated[
        Literal[
            "created",
            "replied",
            "assigned",
            "status_changed",
            "note",
            "resolved",
            "reopened",
            "closed",
            "other",
        ]
        | None,
        m.enum("What happened.", synonyms=("event", "action", "type"), needed=True),
    ] = None
    occurred_at: Annotated[
        dt.datetime | None, m.timestamp("When.", synonyms=("timestamp", "date", "created"), needed=True)
    ] = None
    actor: Annotated[
        Literal["customer", "agent", "system"] | None,
        m.enum("Who did it.", synonyms=("actor", "author type", "by")),
    ] = None
    employee_id: Annotated[UUID | None, m.ref("employee", "The agent.")] = None
    to_status: Annotated[
        str | None, m.text("The status it moved to.", synonyms=("new status", "to status"))
    ] = None


@m.entity(
    "csat_response",
    domain=Domain.SUPPORT,
    kind=EntityKind.FACT,
    label="Satisfaction response",
    description="A customer's rating: CSAT after a ticket, an NPS or effort survey answer.",
    synonyms=("csat", "nps", "rating", "feedback", "survey response", "review"),
)
class CsatResponse(CoreEntity):
    kind: Annotated[
        Literal["csat", "nps", "ces", "other"] | None, m.enum("Which survey.", synonyms=("type", "survey"))
    ] = None
    ticket_id: Annotated[UUID | None, m.ref("ticket", "The ticket rated.")] = None
    person_id: Annotated[UUID | None, m.ref("person", "Who answered.")] = None
    party_id: Annotated[UUID | None, m.ref("party", "The customer.")] = None
    responded_at: Annotated[
        dt.datetime | None, m.timestamp("When.", synonyms=("date", "submitted at", "responded"), needed=True)
    ] = None
    score: Annotated[
        int | None,
        m.integer(
            "The score given.", synonyms=("score", "rating", "nps score", "stars"), needed=True, required=True
        ),
    ] = None
    scale_max: Annotated[
        int | None, m.integer("Highest score possible: 5, 10 ...", synonyms=("out of", "scale"))
    ] = None
    comment: Annotated[
        str | None,
        m.text("What they wrote.", synonyms=("comment", "feedback", "remarks", "review"), pii=Pii.PII),
    ] = None

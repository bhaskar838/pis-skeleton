"""Sales/CRM domain (SPEC §6.3): leads, deals and the pipeline they move through, sales activities and quotes."""

from __future__ import annotations

import datetime as dt
import decimal as dec
from typing import Annotated, Literal
from uuid import UUID

from dcs_cbm import model as m
from dcs_cbm.model import CoreEntity, Domain, EntityKind, Pii

DIM, FACT = EntityKind.DIMENSION, EntityKind.FACT


@m.entity(
    "lead",
    domain=Domain.SALES,
    kind=DIM,
    label="Lead",
    description="Someone who showed interest and is not yet a customer: a form fill, an enquiry, a walk-in.",
    synonyms=("lead", "enquiry", "inquiry", "prospect", "form submission", "walk-in", "query"),
)
class Lead(CoreEntity):
    code: Annotated[
        str | None, m.text("The lead's ID in the source.", synonyms=("lead id", "enquiry no", "enquiry id"))
    ] = None
    person_id: Annotated[UUID | None, m.ref("person", "The person, once known.")] = None
    party_id: Annotated[UUID | None, m.ref("party", "The company or account, once known.")] = None
    full_name: Annotated[
        str | None,
        m.text(
            "The lead's name.",
            synonyms=("name", "lead name", "full name", "contact name", "customer name"),
            pii=Pii.PII,
            semantic="person_name",
        ),
    ] = None
    email: Annotated[
        str | None,
        m.text("E-mail address.", synonyms=("email", "e-mail", "email id"), pii=Pii.PII, semantic="email"),
    ] = None
    phone_e164: Annotated[
        str | None,
        m.text(
            "Phone number in E.164 form.",
            synonyms=("phone", "mobile", "mobile no", "contact no", "whatsapp", "phone number"),
            pii=Pii.PII,
            semantic="phone",
        ),
    ] = None
    company_name: Annotated[
        str | None,
        m.text(
            "The company the lead works for.",
            synonyms=("company", "company name", "organisation", "business name"),
            pii=Pii.PII,
            semantic="org_name",
        ),
    ] = None
    source: Annotated[
        str | None,
        m.text(
            "Where the lead came from: a campaign, a form, a referral, a walk-in.",
            synonyms=("source", "lead source", "utm source", "channel", "platform", "medium"),
            needed=True,
        ),
    ] = None
    campaign_id: Annotated[UUID | None, m.ref("campaign", "The campaign that brought the lead.")] = None
    owner_employee_id: Annotated[
        UUID | None, m.ref("employee", "Who works the lead.", synonyms=("owner", "assigned to", "sales rep"))
    ] = None
    status: Annotated[
        Literal["new", "contacted", "qualified", "converted", "lost", "other"] | None,
        m.enum("Where the lead stands.", synonyms=("status", "lead status", "stage"), needed=True),
    ] = None
    interest: Annotated[
        str | None,
        m.text(
            "What the lead asked about: a product, a plan, a service.",
            synonyms=("interested in", "requirement", "product", "service"),
        ),
    ] = None
    converted_at: Annotated[
        dt.datetime | None, m.timestamp("When the lead became a customer.", synonyms=("converted on",))
    ] = None
    lost_reason: Annotated[
        str | None,
        m.text("Why the lead was lost.", synonyms=("lost reason", "reason", "not interested reason")),
    ] = None


@m.entity(
    "pipeline",
    domain=Domain.SALES,
    kind=DIM,
    label="Pipeline",
    description="A sales pipeline: the sequence of stages deals go through.",
    synonyms=("pipeline", "sales pipeline", "funnel"),
)
class Pipeline(CoreEntity):
    name: Annotated[
        str | None, m.text("The pipeline's name.", synonyms=("pipeline", "pipeline name"), required=True)
    ] = None
    code: Annotated[str | None, m.text("The pipeline's ID in the source.", synonyms=("pipeline id",))] = None


@m.entity(
    "pipeline_stage",
    domain=Domain.SALES,
    kind=DIM,
    label="Pipeline stage",
    description="One stage of a sales pipeline, with its order and the win probability the business gives it.",
    synonyms=("stage", "deal stage", "pipeline stage"),
)
class PipelineStage(CoreEntity):
    pipeline_id: Annotated[UUID | None, m.ref("pipeline", "The pipeline.", needed=True)] = None
    name: Annotated[
        str | None, m.text("The stage's name.", synonyms=("stage", "stage name", "deal stage"), required=True)
    ] = None
    code: Annotated[str | None, m.text("The stage's ID in the source.", synonyms=("stage id",))] = None
    position: Annotated[
        int | None,
        m.integer("The stage's place in the pipeline, from 1.", synonyms=("order", "position", "sequence")),
    ] = None
    probability: Annotated[
        dec.Decimal | None,
        m.decimal(
            "Win probability of a deal in this stage, 0 to 1.",
            precision=5,
            scale=4,
            synonyms=("probability", "win probability"),
        ),
    ] = None
    outcome: Annotated[
        Literal["open", "won", "lost"] | None,
        m.enum(
            "Open, or the won or lost end of the pipeline.",
            synonyms=("closed won", "closed lost", "is closed"),
        ),
    ] = None


@m.entity(
    "opportunity",
    domain=Domain.SALES,
    kind=DIM,
    label="Opportunity",
    description="A deal the business is working to win: who, how much, which stage, when it should close.",
    synonyms=("opportunity", "deal", "deals", "sales opportunity", "proposal"),
)
class Opportunity(CoreEntity):
    code: Annotated[
        str | None, m.text("The deal's ID in the source.", synonyms=("deal id", "opportunity id"))
    ] = None
    name: Annotated[
        str | None,
        m.text("The deal's name.", synonyms=("deal name", "opportunity name", "title"), needed=True),
    ] = None
    party_id: Annotated[
        UUID | None, m.ref("party", "The customer.", synonyms=("company", "account", "client"), needed=True)
    ] = None
    person_id: Annotated[UUID | None, m.ref("person", "The main contact.")] = None
    pipeline_id: Annotated[UUID | None, m.ref("pipeline", "The pipeline.")] = None
    stage_id: Annotated[
        UUID | None,
        m.ref("pipeline_stage", "The current stage.", synonyms=("stage", "deal stage"), needed=True),
    ] = None
    currency: Annotated[str | None, m.currency("Currency of the amount.", synonyms=("currency",))] = None
    amount_minor: Annotated[
        int | None,
        m.money(
            "The deal's value, in minor units.",
            synonyms=("amount", "deal value", "value", "deal amount", "expected revenue"),
            needed=True,
        ),
    ] = None
    probability: Annotated[
        dec.Decimal | None,
        m.decimal(
            "Win probability, 0 to 1.", precision=5, scale=4, synonyms=("probability", "win probability")
        ),
    ] = None
    expected_close: Annotated[
        dt.date | None,
        m.date(
            "When it should close.", synonyms=("close date", "expected close", "closing date"), needed=True
        ),
    ] = None
    status: Annotated[
        Literal["open", "won", "lost", "abandoned"] | None,
        m.enum("Open, won, lost or abandoned.", synonyms=("status", "deal status", "result"), needed=True),
    ] = None
    won_at: Annotated[
        dt.datetime | None, m.timestamp("When the deal was won.", synonyms=("won on", "won date"))
    ] = None
    lost_at: Annotated[
        dt.datetime | None, m.timestamp("When the deal was lost.", synonyms=("lost on", "lost date"))
    ] = None
    lost_reason: Annotated[
        str | None, m.text("Why the deal was lost.", synonyms=("lost reason", "closed lost reason", "reason"))
    ] = None
    source_campaign_id: Annotated[
        UUID | None, m.ref("campaign", "The campaign the deal came from.", synonyms=("campaign", "source"))
    ] = None
    lead_id: Annotated[UUID | None, m.ref("lead", "The lead the deal grew from.")] = None
    owner_employee_id: Annotated[
        UUID | None, m.ref("employee", "Who owns the deal.", synonyms=("owner", "deal owner", "sales rep"))
    ] = None


@m.entity(
    "opportunity_stage_history",
    domain=Domain.SALES,
    kind=FACT,
    label="Opportunity stage change",
    description="A deal moving from one stage to another, and when.",
    synonyms=("stage history", "deal history", "stage change"),
)
class OpportunityStageHistory(CoreEntity):
    opportunity_id: Annotated[UUID | None, m.ref("opportunity", "The deal.", required=True)] = None
    from_stage_id: Annotated[UUID | None, m.ref("pipeline_stage", "The stage it left.")] = None
    to_stage_id: Annotated[UUID | None, m.ref("pipeline_stage", "The stage it entered.", needed=True)] = None
    changed_at: Annotated[
        dt.datetime | None,
        m.timestamp("When it moved.", synonyms=("changed at", "date", "entered stage at"), needed=True),
    ] = None
    changed_by_employee_id: Annotated[UUID | None, m.ref("employee", "Who moved it.")] = None


@m.entity(
    "activity",
    domain=Domain.SALES,
    kind=FACT,
    label="Activity",
    description="A sales or service touch: a call, an e-mail, a meeting, a task or a note.",
    synonyms=("activity", "activities", "call log", "follow up", "task", "meeting", "note"),
)
class Activity(CoreEntity):
    kind: Annotated[
        Literal["call", "email", "meeting", "task", "note", "message", "visit", "other"] | None,
        m.enum("Call, e-mail, meeting, task or note.", synonyms=("type", "activity type"), needed=True),
    ] = None
    subject: Annotated[
        str | None, m.text("The subject or title.", synonyms=("subject", "title", "purpose"), pii=Pii.PII)
    ] = None
    occurred_at: Annotated[
        dt.datetime | None,
        m.timestamp(
            "When it happened, or is due.",
            synonyms=("date", "time", "due date", "activity date"),
            needed=True,
        ),
    ] = None
    duration_minutes: Annotated[
        int | None, m.integer("How long it took, in minutes.", synonyms=("duration", "minutes"))
    ] = None
    direction: Annotated[
        Literal["inbound", "outbound", "internal"] | None,
        m.enum("Who started it.", synonyms=("direction", "incoming", "outgoing")),
    ] = None
    outcome: Annotated[
        str | None, m.text("What came of it.", synonyms=("outcome", "result", "disposition", "remarks"))
    ] = None
    status: Annotated[
        Literal["planned", "done", "cancelled", "other"] | None,
        m.enum("Planned, done or cancelled.", synonyms=("status",)),
    ] = None
    party_id: Annotated[UUID | None, m.ref("party", "The customer.")] = None
    person_id: Annotated[UUID | None, m.ref("person", "The contact.")] = None
    lead_id: Annotated[UUID | None, m.ref("lead", "The lead.")] = None
    opportunity_id: Annotated[UUID | None, m.ref("opportunity", "The deal.")] = None
    employee_id: Annotated[
        UUID | None, m.ref("employee", "Who did it.", synonyms=("owner", "assigned to", "done by"))
    ] = None


@m.entity(
    "quote",
    domain=Domain.SALES,
    kind=DIM,
    label="Quote",
    description="A price offer sent to a customer: an estimate, a quotation or a proforma invoice.",
    synonyms=("quote", "quotation", "estimate", "proforma", "proforma invoice", "offer"),
)
class Quote(CoreEntity):
    number: Annotated[
        str | None,
        m.text(
            "The quote's number.", synonyms=("quote no", "quotation no", "estimate no", "ref no"), needed=True
        ),
    ] = None
    party_id: Annotated[UUID | None, m.ref("party", "The customer.", needed=True)] = None
    person_id: Annotated[UUID | None, m.ref("person", "The contact.")] = None
    opportunity_id: Annotated[UUID | None, m.ref("opportunity", "The deal.")] = None
    issued_on: Annotated[
        dt.date | None,
        m.date("When it was sent.", synonyms=("date", "quote date", "quotation date"), needed=True),
    ] = None
    valid_until: Annotated[
        dt.date | None, m.date("When the offer ends.", synonyms=("valid till", "expiry", "valid until"))
    ] = None
    status: Annotated[
        Literal["draft", "sent", "accepted", "declined", "expired", "invoiced", "other"] | None,
        m.enum("Where the quote stands.", synonyms=("status",), needed=True),
    ] = None
    currency: Annotated[str | None, m.currency("Currency of the amounts.", synonyms=("currency",))] = None
    subtotal_minor: Annotated[
        int | None,
        m.money("Total before tax and discount, in minor units.", synonyms=("subtotal", "sub total")),
    ] = None
    discount_minor: Annotated[int | None, m.money("Discount, in minor units.", synonyms=("discount",))] = None
    tax_minor: Annotated[int | None, m.money("Tax, in minor units.", synonyms=("tax", "gst", "vat"))] = None
    total_minor: Annotated[
        int | None,
        m.money(
            "The total, in minor units.",
            synonyms=("total", "grand total", "amount", "net amount"),
            needed=True,
        ),
    ] = None

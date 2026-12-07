"""Operations domain (SPEC §6.3): where the business runs and what it sells as memberships. Inventory, purchasing,
shipments and bookings follow with the rest of v1 (P2-T2b)."""

from __future__ import annotations

import datetime as dt
from typing import Annotated, Literal
from uuid import UUID

from dcs_cbm import model as m
from dcs_cbm.model import CoreEntity, Domain, EntityKind


@m.entity(
    "location",
    domain=Domain.OPERATIONS,
    kind=EntityKind.DIMENSION,
    label="Location",
    description="A place where the business operates: a branch, store, warehouse, office, clinic or studio.",
    synonyms=("branch", "store", "outlet", "shop", "warehouse", "godown", "centre", "site"),
)
class Location(CoreEntity):
    name: Annotated[
        str | None,
        m.text(
            "The location's name.",
            synonyms=("branch name", "store name", "outlet", "location", "centre name", "branch"),
            needed=True,
            required=True,
        ),
    ] = None
    code: Annotated[
        str | None,
        m.text(
            "The location's code in the source system.", synonyms=("branch code", "store code", "location id")
        ),
    ] = None
    kind: Annotated[
        Literal["branch", "store", "warehouse", "office", "clinic", "studio", "factory", "online", "other"]
        | None,
        m.enum("What kind of place it is.", synonyms=("location type", "type"), needed=True),
    ] = None
    status: Annotated[
        Literal["active", "temporarily_closed", "closed", "planned"] | None,
        m.enum("Whether the location is open.", synonyms=("status", "open"), needed=True),
    ] = None
    parent_location_id: Annotated[
        UUID | None,
        m.ref("location", "The location this one belongs to (a store's region or a warehouse's site)."),
    ] = None
    city: Annotated[
        str | None, m.text("City or town.", synonyms=("city", "town"), needed=True, semantic="city")
    ] = None
    state: Annotated[str | None, m.text("State or province.", synonyms=("state",), semantic="state")] = None
    postal_code: Annotated[
        str | None, m.text("PIN or postal code.", synonyms=("pin", "pincode", "zip"), semantic="pin_code")
    ] = None
    country_code: Annotated[str | None, m.country("Country.", synonyms=("country",))] = None
    timezone: Annotated[
        str | None,
        m.text(
            "IANA time zone (Asia/Kolkata).", synonyms=("timezone", "time zone", "tz"), semantic="timezone"
        ),
    ] = None
    opened_on: Annotated[
        dt.date | None,
        m.date(
            "The day the location opened.",
            synonyms=("opened on", "opening date", "launch date", "start date"),
        ),
    ] = None
    closed_on: Annotated[
        dt.date | None, m.date("The day the location closed.", synonyms=("closed on", "closing date"))
    ] = None


@m.entity(
    "membership",
    domain=Domain.OPERATIONS,
    kind=EntityKind.DIMENSION,
    label="Membership",
    description=(
        "A member's plan at a gym, club, school or other membership business: which plan, from when to when, at "
        "what fee."
    ),
    synonyms=("membership", "member", "subscription plan", "package", "enrolment", "plan"),
)
class Membership(CoreEntity):
    party_id: Annotated[UUID | None, m.ref("party", "The customer account that holds the membership.")] = None
    person_id: Annotated[UUID | None, m.ref("person", "The member.", needed=True)] = None
    location_id: Annotated[UUID | None, m.ref("location", "The member's home location.")] = None
    member_code: Annotated[
        str | None,
        m.text(
            "The membership or card number.",
            synonyms=("member id", "membership no", "member no", "card no", "enrolment no"),
        ),
    ] = None
    plan_name: Annotated[
        str | None,
        m.text(
            "The plan or package name.",
            synonyms=("plan", "package", "membership type", "plan name", "scheme"),
            needed=True,
        ),
    ] = None
    plan_code: Annotated[str | None, m.text("The plan's code.", synonyms=("plan code", "package code"))] = (
        None
    )
    status: Annotated[
        Literal["active", "frozen", "expired", "cancelled", "pending", "other"] | None,
        m.enum("The membership's state.", synonyms=("status", "membership status"), needed=True),
    ] = None
    start_date: Annotated[
        dt.date | None,
        m.date(
            "First day of the membership.",
            synonyms=("start date", "joined", "joining date", "from", "valid from", "doj", "admission date"),
            needed=True,
        ),
    ] = None
    end_date: Annotated[
        dt.date | None,
        m.date(
            "Last day of the membership.",
            synonyms=("end date", "expiry", "expiry date", "valid till", "valid to", "renewal date"),
            needed=True,
        ),
    ] = None
    cancelled_on: Annotated[
        dt.date | None,
        m.date("The day the membership was cancelled.", synonyms=("cancelled on", "cancel date")),
    ] = None
    auto_renew: Annotated[
        bool | None, m.boolean("Renews by itself at the end date.", synonyms=("auto renew", "autopay"))
    ] = None
    billing_period: Annotated[
        Literal["one_time", "daily", "weekly", "monthly", "quarterly", "half_yearly", "yearly", "other"]
        | None,
        m.enum("How often the fee is charged.", synonyms=("duration", "billing cycle", "tenure", "period")),
    ] = None
    currency: Annotated[
        str | None, m.currency("Currency of the fee and discount.", synonyms=("currency",))
    ] = None
    fee_minor: Annotated[
        int | None,
        m.money(
            "The fee per billing period, in minor units.",
            synonyms=("fee", "fees", "amount", "price", "plan amount", "membership fee", "rs", "amt"),
            needed=True,
        ),
    ] = None
    discount_minor: Annotated[
        int | None,
        m.money("Discount given on the fee, in minor units.", synonyms=("discount", "concession", "offer")),
    ] = None
    sessions_included: Annotated[
        int | None,
        m.integer("Sessions or visits the plan includes.", synonyms=("sessions", "visits", "classes")),
    ] = None
    sessions_used: Annotated[
        int | None,
        m.integer("Sessions or visits used so far.", synonyms=("sessions used", "visits used", "attended")),
    ] = None
    channel: Annotated[
        str | None,
        m.text(
            "Where it was sold: walk-in, website, app or a partner.",
            synonyms=("channel", "source", "sold via"),
        ),
    ] = None

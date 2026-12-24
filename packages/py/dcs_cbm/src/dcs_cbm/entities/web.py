"""Web/Product domain (SPEC §6.3): site traffic and search performance by day, sessions and product events, where a
source has them raw."""

from __future__ import annotations

import datetime as dt
import decimal as dec
from typing import Annotated, Literal
from uuid import UUID

from dcs_cbm import model as m
from dcs_cbm.model import CoreEntity, Domain, EntityKind, Pii

DEVICES = Literal["desktop", "mobile", "tablet", "other"]


@m.entity(
    "web_traffic_daily",
    domain=Domain.WEB,
    kind=EntityKind.FACT,
    label="Daily web traffic",
    description="A website's or app's traffic on one day, by source and medium: sessions, users, conversions.",
    synonyms=("web traffic", "analytics", "traffic report", "google analytics", "sessions report"),
)
class WebTrafficDaily(CoreEntity):
    date: Annotated[
        dt.date | None, m.date("The day.", synonyms=("date", "day"), needed=True, required=True)
    ] = None
    source: Annotated[
        str | None,
        m.text("Traffic source.", synonyms=("source", "session source", "utm source"), needed=True),
    ] = None
    medium: Annotated[
        str | None, m.text("Traffic medium.", synonyms=("medium", "session medium", "utm medium"))
    ] = None
    campaign_id: Annotated[
        UUID | None, m.ref("campaign", "The campaign.", synonyms=("campaign", "session campaign"))
    ] = None
    landing_page: Annotated[
        str | None, m.text("Landing page.", synonyms=("landing page", "page path", "page"))
    ] = None
    device: Annotated[DEVICES | None, m.enum("Device type.", synonyms=("device", "device category"))] = None
    country_code: Annotated[str | None, m.country("Visitors' country.", synonyms=("country",))] = None
    sessions: Annotated[int | None, m.integer("Sessions.", synonyms=("sessions", "visits"), needed=True)] = (
        None
    )
    users: Annotated[
        int | None, m.integer("Users.", synonyms=("users", "total users", "active users", "visitors"))
    ] = None
    new_users: Annotated[int | None, m.integer("New users.", synonyms=("new users",))] = None
    pageviews: Annotated[
        int | None,
        m.integer("Page views.", synonyms=("pageviews", "page views", "views", "screen page views")),
    ] = None
    bounces: Annotated[int | None, m.integer("Sessions that left after one page.", synonyms=("bounces",))] = (
        None
    )
    conversions: Annotated[
        dec.Decimal | None,
        m.decimal(
            "Conversions (key events).",
            precision=14,
            scale=2,
            synonyms=("conversions", "key events", "goal completions", "transactions"),
        ),
    ] = None
    currency: Annotated[str | None, m.currency("Currency of the revenue.", synonyms=("currency",))] = None
    revenue_minor: Annotated[
        int | None,
        m.money("Revenue, in minor units.", synonyms=("revenue", "purchase revenue", "total revenue")),
    ] = None


@m.entity(
    "web_session",
    domain=Domain.WEB,
    kind=EntityKind.FACT,
    label="Web session",
    description="One visit to a website or app, where the source exports them one by one.",
    synonyms=("session", "sessions", "visit", "visits"),
)
class WebSession(CoreEntity):
    session_key: Annotated[
        str | None, m.text("The session's ID.", synonyms=("session id", "ga session id"), needed=True)
    ] = None
    visitor_key: Annotated[
        str | None,
        m.text(
            "The visitor's pseudonymous ID (cookie or device).",
            synonyms=("user pseudo id", "client id", "visitor id", "device id"),
            pii=Pii.PII,
        ),
    ] = None
    person_id: Annotated[UUID | None, m.ref("person", "The person, once known.")] = None
    started_at: Annotated[
        dt.datetime | None,
        m.timestamp(
            "When it began.",
            synonyms=("session start", "timestamp", "start time"),
            needed=True,
            required=True,
        ),
    ] = None
    duration_seconds: Annotated[
        int | None,
        m.integer("Length in seconds.", synonyms=("duration", "engagement time", "session duration")),
    ] = None
    pageviews: Annotated[
        int | None, m.integer("Pages seen.", synonyms=("pageviews", "pages", "page views"))
    ] = None
    source: Annotated[str | None, m.text("Traffic source.", synonyms=("source", "utm source"))] = None
    medium: Annotated[str | None, m.text("Traffic medium.", synonyms=("medium", "utm medium"))] = None
    campaign_id: Annotated[UUID | None, m.ref("campaign", "The campaign.")] = None
    landing_page: Annotated[str | None, m.text("First page.", synonyms=("landing page", "entry page"))] = None
    device: Annotated[DEVICES | None, m.enum("Device type.", synonyms=("device", "device category"))] = None
    country_code: Annotated[str | None, m.country("Visitor's country.", synonyms=("country",))] = None
    converted: Annotated[
        bool | None, m.boolean("Ended in a conversion.", synonyms=("converted", "conversion"))
    ] = None


@m.entity(
    "product_event",
    domain=Domain.WEB,
    kind=EntityKind.FACT,
    label="Product event",
    description="Something a visitor or user did on a site or in an app: a page view, add to cart, sign-up, purchase.",
    synonyms=("event", "events", "analytics events", "tracking events", "clickstream", "ga4 events"),
)
class ProductEvent(CoreEntity):
    event_name: Annotated[
        str | None,
        m.text("The event's name.", synonyms=("event", "event name", "action"), needed=True, required=True),
    ] = None
    occurred_at: Annotated[
        dt.datetime | None,
        m.timestamp(
            "When.",
            synonyms=("event timestamp", "timestamp", "time", "event time"),
            needed=True,
            required=True,
        ),
    ] = None
    visitor_key: Annotated[
        str | None,
        m.text(
            "The visitor's pseudonymous ID.",
            synonyms=("user pseudo id", "client id", "anonymous id", "device id"),
            pii=Pii.PII,
        ),
    ] = None
    session_key: Annotated[
        str | None, m.text("The session's ID.", synonyms=("session id", "ga session id"))
    ] = None
    person_id: Annotated[UUID | None, m.ref("person", "The person, once known.", synonyms=("user id",))] = (
        None
    )
    platform: Annotated[
        Literal["web", "ios", "android", "other"] | None,
        m.enum("Web or app.", synonyms=("platform", "stream")),
    ] = None
    page: Annotated[
        str | None, m.text("Page or screen.", synonyms=("page location", "page", "screen", "url"))
    ] = None
    currency: Annotated[str | None, m.currency("Currency of the value.", synonyms=("currency",))] = None
    value_minor: Annotated[
        int | None,
        m.money("The event's value, in minor units.", synonyms=("value", "event value", "revenue")),
    ] = None


@m.entity(
    "search_performance_daily",
    domain=Domain.WEB,
    kind=EntityKind.FACT,
    label="Daily search performance",
    description=(
        "How a website did in unpaid search on one day, by search query and page: clicks, impressions, "
        "click-through rate, average position. A search engine leaves out rare queries, so the rows add up to less "
        "than the site's total."
    ),
    synonyms=(
        "search performance",
        "search console",
        "google search console",
        "search queries",
        "seo report",
    ),
)
class SearchPerformanceDaily(CoreEntity):
    date: Annotated[
        dt.date | None, m.date("The day.", synonyms=("date", "day"), needed=True, required=True)
    ] = None
    query: Annotated[
        str | None,
        m.text(
            "What people searched for.",
            synonyms=("query", "search query", "queries", "top queries"),
            needed=True,
        ),
    ] = None
    page: Annotated[
        str | None, m.text("The page shown.", synonyms=("page", "url", "pages", "top pages"), needed=True)
    ] = None
    country_code: Annotated[str | None, m.country("Searchers' country.", synonyms=("country",))] = None
    device: Annotated[DEVICES | None, m.enum("Device type.", synonyms=("device",))] = None
    clicks: Annotated[int | None, m.integer("Clicks to the site.", synonyms=("clicks",), needed=True)] = None
    impressions: Annotated[
        int | None,
        m.integer("Times the page was shown.", synonyms=("impressions", "impr"), needed=True),
    ] = None
    ctr: Annotated[
        dec.Decimal | None,
        m.decimal(
            "Clicks per impression, from 0 to 1.",
            precision=9,
            scale=6,
            synonyms=("ctr", "click through rate", "clickthrough rate"),
        ),
    ] = None
    position: Annotated[
        dec.Decimal | None,
        m.decimal(
            "Average position in the results; 1 is the top.",
            precision=12,
            scale=6,
            synonyms=("position", "average position", "avg position"),
        ),
    ] = None

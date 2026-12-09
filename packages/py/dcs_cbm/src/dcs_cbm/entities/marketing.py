"""Marketing domain (SPEC §6.3): campaigns and ads with their daily performance, audiences, e-mail campaigns and the
touchpoints that attribute customers to them."""

from __future__ import annotations

import datetime as dt
import decimal as dec
from typing import Annotated, Literal
from uuid import UUID

from dcs_cbm import model as m
from dcs_cbm.model import CoreEntity, Domain, EntityKind

DIM, FACT = EntityKind.DIMENSION, EntityKind.FACT
PLATFORMS = Literal[
    "meta",
    "google",
    "linkedin",
    "microsoft",
    "x",
    "tiktok",
    "snapchat",
    "amazon",
    "youtube",
    "email",
    "other",
]


@m.entity(
    "ad_account",
    domain=Domain.MARKETING,
    kind=DIM,
    label="Ad account",
    description="An advertising account on an ad platform: Meta, Google, LinkedIn and others.",
    synonyms=("ad account", "advertiser", "account"),
)
class AdAccount(CoreEntity):
    platform: Annotated[
        PLATFORMS | None,
        m.enum("The ad platform.", synonyms=("platform", "network", "publisher"), needed=True),
    ] = None
    code: Annotated[
        str | None,
        m.text("The account's ID on the platform.", synonyms=("account id", "customer id", "ad account id")),
    ] = None
    name: Annotated[str | None, m.text("The account's name.", synonyms=("account name", "account"))] = None
    currency: Annotated[str | None, m.currency("The account's billing currency.", synonyms=("currency",))] = (
        None
    )
    timezone: Annotated[
        str | None,
        m.text("The account's reporting time zone (IANA name).", synonyms=("time zone", "timezone")),
    ] = None


@m.entity(
    "campaign",
    domain=Domain.MARKETING,
    kind=DIM,
    label="Campaign",
    description="A marketing campaign: an ad campaign, an offer, an event or a referral drive.",
    synonyms=("campaign", "campaigns", "promotion", "drive", "utm campaign"),
)
class Campaign(CoreEntity):
    ad_account_id: Annotated[UUID | None, m.ref("ad_account", "The ad account, for ad campaigns.")] = None
    platform: Annotated[
        PLATFORMS | None, m.enum("Where it runs.", synonyms=("platform", "network", "channel"))
    ] = None
    code: Annotated[str | None, m.text("The campaign's ID in the source.", synonyms=("campaign id",))] = None
    name: Annotated[
        str | None,
        m.text("The campaign's name.", synonyms=("campaign", "campaign name"), needed=True, required=True),
    ] = None
    objective: Annotated[
        str | None,
        m.text(
            "What it is for: leads, sales, traffic, awareness ...",
            synonyms=("objective", "goal", "campaign type"),
        ),
    ] = None
    status: Annotated[
        Literal["draft", "active", "paused", "ended", "archived", "other"] | None,
        m.enum("Where the campaign stands.", synonyms=("status", "delivery", "state")),
    ] = None
    starts_on: Annotated[
        dt.date | None, m.date("First day.", synonyms=("start date", "starts", "from", "start"), needed=True)
    ] = None
    ends_on: Annotated[dt.date | None, m.date("Last day.", synonyms=("end date", "ends", "to", "end"))] = None
    currency: Annotated[str | None, m.currency("Currency of the budget.", synonyms=("currency",))] = None
    budget_minor: Annotated[
        int | None,
        m.money("The budget, in minor units.", synonyms=("budget", "total budget", "daily budget")),
    ] = None
    utm_source: Annotated[
        str | None, m.text("Its utm_source tag.", synonyms=("utm source", "utm_source"))
    ] = None
    utm_medium: Annotated[
        str | None, m.text("Its utm_medium tag.", synonyms=("utm medium", "utm_medium"))
    ] = None


@m.entity(
    "ad_group",
    domain=Domain.MARKETING,
    kind=DIM,
    label="Ad group",
    description="Ads in a campaign that share a budget and targeting: an ad set on Meta, an ad group on Google.",
    synonyms=("ad group", "ad set", "adset", "line item"),
)
class AdGroup(CoreEntity):
    campaign_id: Annotated[UUID | None, m.ref("campaign", "The campaign.", needed=True)] = None
    code: Annotated[
        str | None, m.text("The ad group's ID on the platform.", synonyms=("ad group id", "ad set id"))
    ] = None
    name: Annotated[
        str | None, m.text("The ad group's name.", synonyms=("ad group", "ad set", "ad set name"))
    ] = None
    status: Annotated[
        Literal["active", "paused", "ended", "archived", "other"] | None,
        m.enum("Where it stands.", synonyms=("status", "delivery")),
    ] = None
    targeting: Annotated[
        str | None,
        m.text("Who it targets, as the platform describes it.", synonyms=("targeting", "audience")),
    ] = None


@m.entity(
    "ad",
    domain=Domain.MARKETING,
    kind=DIM,
    label="Ad",
    description="One ad or creative.",
    synonyms=("ad", "ads", "creative", "advert"),
)
class Ad(CoreEntity):
    ad_group_id: Annotated[UUID | None, m.ref("ad_group", "The ad group.")] = None
    campaign_id: Annotated[UUID | None, m.ref("campaign", "The campaign.", needed=True)] = None
    code: Annotated[str | None, m.text("The ad's ID on the platform.", synonyms=("ad id", "creative id"))] = (
        None
    )
    name: Annotated[str | None, m.text("The ad's name.", synonyms=("ad name", "ad", "creative name"))] = None
    format: Annotated[
        Literal["image", "video", "carousel", "text", "search", "collection", "other"] | None,
        m.enum("The ad's format.", synonyms=("format", "ad type", "creative type")),
    ] = None
    status: Annotated[
        Literal["active", "paused", "ended", "archived", "other"] | None,
        m.enum("Where it stands.", synonyms=("status", "delivery")),
    ] = None
    landing_url: Annotated[
        str | None,
        m.text("Where the ad leads.", synonyms=("url", "landing page", "final url", "link"), semantic="url"),
    ] = None


@m.entity(
    "ad_performance_daily",
    domain=Domain.MARKETING,
    kind=FACT,
    label="Daily ad performance",
    description="What an ad, ad group or campaign did on one day: impressions, clicks, spend and conversions.",
    synonyms=(
        "ad performance",
        "ads report",
        "campaign report",
        "ad spend",
        "insights",
        "performance report",
    ),
)
class AdPerformanceDaily(CoreEntity):
    date: Annotated[
        dt.date | None,
        m.date("The day.", synonyms=("date", "day", "reporting starts"), needed=True, required=True),
    ] = None
    campaign_id: Annotated[UUID | None, m.ref("campaign", "The campaign.", needed=True)] = None
    ad_group_id: Annotated[UUID | None, m.ref("ad_group", "The ad group.")] = None
    ad_id: Annotated[UUID | None, m.ref("ad", "The ad.")] = None
    impressions: Annotated[
        int | None, m.integer("Times shown.", synonyms=("impressions", "impr"), needed=True)
    ] = None
    reach: Annotated[int | None, m.integer("People reached.", synonyms=("reach",))] = None
    clicks: Annotated[
        int | None, m.integer("Clicks.", synonyms=("clicks", "link clicks", "clicks (all)"), needed=True)
    ] = None
    currency: Annotated[
        str | None, m.currency("Currency of the spend and value.", synonyms=("currency",))
    ] = None
    spend_minor: Annotated[
        int | None,
        m.money(
            "Spend, in minor units.",
            synonyms=("spend", "cost", "amount spent", "amount spent (inr)"),
            needed=True,
        ),
    ] = None
    conversions: Annotated[
        dec.Decimal | None,
        m.decimal(
            "Conversions the platform counted (may be fractional).",
            precision=14,
            scale=2,
            synonyms=("conversions", "results", "purchases", "leads"),
            needed=True,
        ),
    ] = None
    conversion_value_minor: Annotated[
        int | None,
        m.money(
            "Value of the conversions, in minor units.",
            synonyms=("conversion value", "purchase value", "revenue", "purchases conversion value"),
            needed=True,
        ),
    ] = None
    video_views: Annotated[
        int | None, m.integer("Video views.", synonyms=("video views", "views", "thruplays"))
    ] = None


@m.entity(
    "audience_segment",
    domain=Domain.MARKETING,
    kind=DIM,
    label="Audience segment",
    description="A named group of customers or contacts the business markets to: a list, a segment, an audience.",
    synonyms=("segment", "audience", "list", "mailing list", "custom audience"),
)
class AudienceSegment(CoreEntity):
    name: Annotated[
        str | None,
        m.text("The segment's name.", synonyms=("segment", "audience", "list name"), required=True),
    ] = None
    code: Annotated[
        str | None, m.text("The segment's ID in the source.", synonyms=("segment id", "list id"))
    ] = None
    platform: Annotated[PLATFORMS | None, m.enum("Where it lives.", synonyms=("platform", "tool"))] = None
    definition: Annotated[
        str | None,
        m.text("How members are chosen, as the source describes it.", synonyms=("rule", "criteria")),
    ] = None
    size: Annotated[int | None, m.integer("Members.", synonyms=("size", "members", "contacts", "count"))] = (
        None
    )


@m.entity(
    "email_campaign",
    domain=Domain.MARKETING,
    kind=DIM,
    label="E-mail campaign",
    description="One e-mail or newsletter sent to a list: its subject, when it went and to how many.",
    synonyms=("email campaign", "newsletter", "mailer", "broadcast", "blast"),
)
class EmailCampaign(CoreEntity):
    campaign_id: Annotated[UUID | None, m.ref("campaign", "The marketing campaign it belongs to.")] = None
    audience_segment_id: Annotated[UUID | None, m.ref("audience_segment", "The list it went to.")] = None
    code: Annotated[str | None, m.text("Its ID in the source.", synonyms=("campaign id", "email id"))] = None
    name: Annotated[str | None, m.text("Its name.", synonyms=("campaign name", "name"), needed=True)] = None
    subject: Annotated[str | None, m.text("The subject line.", synonyms=("subject", "subject line"))] = None
    sent_at: Annotated[
        dt.datetime | None,
        m.timestamp("When it went out.", synonyms=("sent", "send time", "sent on"), needed=True),
    ] = None
    recipients: Annotated[
        int | None, m.integer("Recipients.", synonyms=("recipients", "sent", "delivered to", "emails sent"))
    ] = None


@m.entity(
    "email_event",
    domain=Domain.MARKETING,
    kind=FACT,
    label="E-mail event",
    description="Something a recipient did with a marketing e-mail: delivered, opened, clicked, bounced, unsubscribed.",
    synonyms=("email event", "email activity", "opens", "clicks", "bounces", "unsubscribes"),
)
class EmailEvent(CoreEntity):
    email_campaign_id: Annotated[UUID | None, m.ref("email_campaign", "The e-mail.", needed=True)] = None
    person_id: Annotated[UUID | None, m.ref("person", "The recipient.")] = None
    event_type: Annotated[
        Literal["sent", "delivered", "opened", "clicked", "bounced", "complained", "unsubscribed", "other"]
        | None,
        m.enum(
            "What happened.", synonyms=("event", "activity", "action", "type"), needed=True, required=True
        ),
    ] = None
    occurred_at: Annotated[
        dt.datetime | None,
        m.timestamp("When.", synonyms=("timestamp", "time", "date", "event time"), needed=True),
    ] = None
    url: Annotated[str | None, m.text("The link clicked.", synonyms=("url", "link"), semantic="url")] = None


@m.entity(
    "marketing_touch",
    domain=Domain.MARKETING,
    kind=FACT,
    label="Marketing touch",
    description=(
        "A touchpoint on a customer's way to a conversion: an ad click, a visit from a campaign, an e-mail click, "
        "a referral, with the credit an attribution model gives it."
    ),
    synonyms=("touchpoint", "attribution", "touch", "utm", "first touch", "last touch"),
)
class MarketingTouch(CoreEntity):
    person_id: Annotated[UUID | None, m.ref("person", "Who was touched.")] = None
    party_id: Annotated[UUID | None, m.ref("party", "The customer account.")] = None
    lead_id: Annotated[UUID | None, m.ref("lead", "The lead it produced or moved.")] = None
    campaign_id: Annotated[UUID | None, m.ref("campaign", "The campaign.", needed=True)] = None
    ad_id: Annotated[UUID | None, m.ref("ad", "The ad.")] = None
    channel: Annotated[
        str | None,
        m.text(
            "The channel: paid social, search, e-mail, referral ...", synonyms=("channel", "medium", "source")
        ),
    ] = None
    touched_at: Annotated[
        dt.datetime | None,
        m.timestamp("When.", synonyms=("timestamp", "date", "touch time", "click time"), needed=True),
    ] = None
    touch_type: Annotated[
        Literal["impression", "click", "visit", "email", "referral", "offline", "other"] | None,
        m.enum("What kind of touch.", synonyms=("type", "touch type", "interaction")),
    ] = None
    position: Annotated[
        Literal["first", "middle", "last", "only"] | None,
        m.enum("Its place on the way to the conversion.", synonyms=("position", "touch position")),
    ] = None
    weight: Annotated[
        dec.Decimal | None,
        m.decimal(
            "The credit an attribution model gives it, 0 to 1.",
            precision=5,
            scale=4,
            synonyms=("weight", "credit", "attribution"),
        ),
    ] = None
    landing_url: Annotated[
        str | None, m.text("The page it led to.", synonyms=("landing page", "url", "page"), semantic="url")
    ] = None

"""Meta Ads' stream (P4-T7j2, ADR-0139): each ad's day maps with no model (plan D9).

Bound to the connector (parser ``meta_ads``) and the ``ad_insights`` stream, the template reads the columns Bronze
writes from the Marketing API's insights rows. What it relies on:

* **One row per ad per day** (``date_start``, the ad account's day), keyed by the connector's ``rowKey`` (day and ad),
  so a day read again updates its row; each metric present (the connector writes back a zero Meta leaves out).
* **Money** is decimal text in the ad account's currency (``account_currency``): spend and the purchases' value.
* **Results**: the connector counts Meta's ``purchase`` actions (every channel's together) as ``purchases``, the
  conversions here, and their value as ``purchase_value``. Other actions stay in their child tables for the rules.
* The campaign, ad set and ad stay in ``attributes``.
"""

from __future__ import annotations

from dcs_cbm.templates.format import Dsl, Role, Template, normalise

PARSER = "meta_ads"
CURRENCY = 'upper(trim(col("account_currency")))'


def _role(name: str, *, required: bool = False) -> Role:
    """An insights row's field, by its Bronze column's name."""
    return Role(name, (normalise(name),), required)


def _money(role: str) -> Dsl:
    return Dsl(f'to_minor(cast(col("{role}"), decimal), {CURRENCY})')


AD_INSIGHTS = Template(
    name="meta_ads_ad_insights",
    version=1,
    description="Meta Ads: one row per ad per day",
    target="ad_performance_daily",
    parser=PARSER,
    stream="ad insights",
    roles=(
        _role("date_start", required=True),
        _role("account_currency", required=True),
        _role("impressions", required=True),
        _role("clicks", required=True),
        _role("spend", required=True),
        _role("purchases", required=True),
        _role("purchase_value", required=True),
        _role("rowKey", required=True),
        _role("reach"),
        _role("ad_id"),
    ),
    fields={
        "ad_performance_daily": {
            "date": Dsl('parse_date(col("date_start"), "%Y-%m-%d")'),
            "impressions": Dsl('cast(col("impressions"), int)'),
            "reach": Dsl('cast(col("reach"), int)'),
            "clicks": Dsl('cast(col("clicks"), int)'),
            "currency": Dsl(CURRENCY),
            "spend_minor": _money("spend"),
            "conversions": Dsl('cast(col("purchases"), decimal)'),
            "conversion_value_minor": _money("purchase_value"),
        },
    },
    key=("rowKey",),
    min_roles=6,
)

TEMPLATES = (AD_INSIGHTS,)
STREAMS = frozenset(t.stream for t in TEMPLATES)

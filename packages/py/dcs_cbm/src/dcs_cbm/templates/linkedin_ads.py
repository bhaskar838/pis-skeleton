"""LinkedIn Ads' stream (P4-T7j3, ADR-0140): each ad's day maps with no model (plan D9).

Bound to the connector (parser ``linkedin_ads``) and the ``creative_analytics`` stream, the template reads the columns
Bronze writes from the Marketing API's ``adAnalytics`` elements and what the connector adds to each. What it relies on:

* **One row per ad (creative) per day**: the connector's ``date`` and ``creative``, keyed by ``rowKey`` so a day read
  again updates its row; each metric present (the connector writes back a zero LinkedIn leaves out).
* **Money**: cost (``costInLocalCurrency``) is decimal text in the ad account's currency, which the connector adds
  (``currency``).
* **Results**: website conversions (``externalWebsiteConversions``) are the conversions; LinkedIn reports no value
  for them here. The creative stays in ``attributes``.
"""

from __future__ import annotations

from dcs_cbm.templates.format import Dsl, Role, Template, normalise

PARSER = "linkedin_ads"
CURRENCY = 'upper(trim(col("currency")))'


def _role(name: str, *, required: bool = False) -> Role:
    """An analytics element's field, by its Bronze column's name."""
    return Role(name, (normalise(name),), required)


CREATIVE_ANALYTICS = Template(
    name="linkedin_ads_creative_analytics",
    version=1,
    description="LinkedIn Ads: one row per ad per day",
    target="ad_performance_daily",
    parser=PARSER,
    stream="creative analytics",
    roles=(
        _role("date", required=True),
        _role("currency", required=True),
        _role("impressions", required=True),
        _role("clicks", required=True),
        _role("costInLocalCurrency", required=True),
        _role("externalWebsiteConversions", required=True),
        _role("rowKey", required=True),
        _role("creative"),
    ),
    fields={
        "ad_performance_daily": {
            "date": Dsl('parse_date(col("date"), "%Y-%m-%d")'),
            "impressions": Dsl('cast(col("impressions"), int)'),
            "clicks": Dsl('cast(col("clicks"), int)'),
            "currency": Dsl(CURRENCY),
            "spend_minor": Dsl(f'to_minor(cast(col("costInLocalCurrency"), decimal), {CURRENCY})'),
            "conversions": Dsl('cast(col("externalWebsiteConversions"), decimal)'),
        },
    },
    key=("rowKey",),
    min_roles=6,
)

TEMPLATES = (CREATIVE_ANALYTICS,)
STREAMS = frozenset(t.stream for t in TEMPLATES)

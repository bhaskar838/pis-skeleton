"""Google Ads' stream (P4-T7j, ADR-0138): each ad's day maps with no model (plan D9).

Bound to the connector (parser ``google_ads``) and the ``ad_performance`` stream, the template reads the columns Bronze
writes from the Google Ads API's GAQL rows (camelCase: ``metrics.costMicros``). What it relies on:

* **One row per ad per day** (``segments.date``), each metric present: the connector writes back the zeros proto3
  leaves out, and keys each row by its day, ad group and ad (``rowKey``), so a day read again updates its row.
* **Money in micros**: cost (``costMicros``) is a whole number of millionths of the account's currency
  (``customer.currencyCode``); six digits from the end is the decimal point, then minor units. Conversion value is a
  decimal amount in the same currency.
* **Counts**: impressions and clicks are whole numbers as text; conversions may be fractional (attribution).
* The campaign, ad group and ad stay in ``attributes``: a spec writes references only to the records it creates.
"""

from __future__ import annotations

from dcs_cbm.templates.format import Dsl, Role, Template, normalise

PARSER = "google_ads"
CURRENCY = 'upper(trim(col("customer.currencyCode")))'


def _role(name: str, *, required: bool = False) -> Role:
    """A GAQL row's field, by its Bronze column's name."""
    return Role(name, (normalise(name),), required)


def _micros(role: str) -> Dsl:
    """Millionths as minor units: the decimal point six digits from the end, then the currency's minor units."""
    amount = f'cast(regex_replace(concat("000000", col("{role}")), "([0-9]{{6}})$", ".\\\\1"), decimal)'
    return Dsl(f"to_minor({amount}, {CURRENCY})")


AD_PERFORMANCE = Template(
    name="google_ads_ad_performance",
    version=1,
    description="Google Ads: one row per ad per day",
    target="ad_performance_daily",
    parser=PARSER,
    stream="ad performance",
    roles=(
        _role("segments.date", required=True),
        _role("customer.currencyCode", required=True),
        _role("metrics.impressions", required=True),
        _role("metrics.clicks", required=True),
        _role("metrics.costMicros", required=True),
        _role("metrics.conversions", required=True),
        _role("metrics.conversionsValue", required=True),
        _role("rowKey", required=True),
        _role("adGroupAd.ad.id"),
        _role("campaign.id"),
    ),
    fields={
        "ad_performance_daily": {
            "date": Dsl('parse_date(col("segments.date"), "%Y-%m-%d")'),
            "impressions": Dsl('cast(col("metrics.impressions"), int)'),
            "clicks": Dsl('cast(col("metrics.clicks"), int)'),
            "currency": Dsl(CURRENCY),
            "spend_minor": _micros("metrics.costMicros"),
            "conversions": Dsl('cast(col("metrics.conversions"), decimal)'),
            "conversion_value_minor": Dsl(
                f'to_minor(cast(col("metrics.conversionsValue"), decimal), {CURRENCY})'
            ),
        },
    },
    key=("rowKey",),
    min_roles=6,
)

TEMPLATES = (AD_PERFORMANCE,)
STREAMS = frozenset(t.stream for t in TEMPLATES)

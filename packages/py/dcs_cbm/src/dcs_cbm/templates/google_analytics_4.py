"""Google Analytics 4's stream (P4-T7k, ADR-0141): its daily traffic maps with no model (plan D9).

Bound to the connector (parser ``google_analytics_4``) and the ``traffic_daily`` stream, the template reads the columns
the connector names from the Data API's report rows: aggregated, one row per day, source, medium, campaign and device.
What it relies on:

* **Days** ``YYYY-MM-DD`` in the property's time zone (the connector writes them from GA4's ``YYYYMMDD``); each row
  keyed by the connector's ``rowKey``, so a day read again updates its row.
* **Counts** as text: sessions, users, new users, views; key events (GA4's conversions) may be fractional.
* **Revenue** is decimal text in the property's currency, which the connector adds (``currency``).
* GA4's device categories are the CBM's, a smart TV other; the campaign's name stays in ``attributes``.
"""

from __future__ import annotations

from dcs_cbm.templates.format import Dsl, Role, Template, normalise

PARSER = "google_analytics_4"
CURRENCY = 'upper(trim(col("currency")))'


def _role(name: str, *, required: bool = False) -> Role:
    """A report row's field, by the connector's name for it."""
    return Role(name, (normalise(name),), required)


def _count(role: str) -> Dsl:
    return Dsl(f'cast(col("{role}"), int)')


TRAFFIC_DAILY = Template(
    name="google_analytics_4_traffic_daily",
    version=1,
    description="Google Analytics 4: one row per day, source, medium, campaign and device (aggregated)",
    target="web_traffic_daily",
    parser=PARSER,
    stream="traffic daily",
    roles=(
        _role("date", required=True),
        _role("sessionSource", required=True),
        _role("sessions", required=True),
        _role("rowKey", required=True),
        _role("sessionMedium"),
        _role("deviceCategory"),
        _role("totalUsers"),
        _role("newUsers"),
        _role("screenPageViews"),
        _role("keyEvents"),
        _role("totalRevenue"),
        _role("currency"),
    ),
    fields={
        "web_traffic_daily": {
            "date": Dsl('parse_date(col("date"), "%Y-%m-%d")'),
            "source": "sessionSource",
            "medium": "sessionMedium",
            "device": Dsl(
                'map_values(col("deviceCategory"), {"desktop": "desktop", "mobile": "mobile", "tablet": "tablet"}, '
                '"other")'
            ),
            "sessions": _count("sessions"),
            "users": _count("totalUsers"),
            "new_users": _count("newUsers"),
            "pageviews": _count("screenPageViews"),
            "conversions": Dsl('cast(col("keyEvents"), decimal)'),
            "currency": Dsl(CURRENCY),
            "revenue_minor": Dsl(f'to_minor(cast(col("totalRevenue"), decimal), {CURRENCY})'),
        },
    },
    key=("rowKey",),
    min_roles=4,
)

TEMPLATES = (TRAFFIC_DAILY,)
STREAMS = frozenset(t.stream for t in TEMPLATES)

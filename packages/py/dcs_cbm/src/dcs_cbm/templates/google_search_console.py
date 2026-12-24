"""Google Search Console's stream (P5-T7c, ADR-0165): its daily search performance maps with no model (plan D9).

Bound to the connector (parser ``google_search_console``) and the ``search_performance`` stream, the template reads the
columns the connector names from the Search Analytics API's rows: the top rows, one per day, query, page, country and
device (ADR-0141). What it relies on:

* **Days** ``YYYY-MM-DD``, Google's (Pacific time); each row keyed by the connector's ``rowKey``, so a day read again
  updates its row.
* **Countries** by the two-letter code the connector writes beside Google's three-letter one (``countryCode``); a
  search from a country Google does not know has none.
* **Devices** in capitals: ``DESKTOP``, ``MOBILE``, ``TABLET``.
* The click-through rate from 0 to 1 and the average position, 1 the top, as Google works them out.
"""

from __future__ import annotations

from dcs_cbm.templates.format import Dsl, Role, Template, normalise

PARSER = "google_search_console"


def _role(name: str, *, required: bool = False) -> Role:
    """A row's field, by the connector's name for it."""
    return Role(name, (normalise(name),), required)


SEARCH_PERFORMANCE = Template(
    name="google_search_console_search_performance",
    version=1,
    description="Google Search Console: one row per day, query, page, country and device (aggregated top rows)",
    target="search_performance_daily",
    parser=PARSER,
    stream="search performance",
    roles=(
        _role("date", required=True),
        _role("query", required=True),
        _role("clicks", required=True),
        _role("impressions", required=True),
        _role("rowKey", required=True),
        _role("page"),
        _role("countryCode"),
        _role("device"),
        _role("ctr"),
        _role("position"),
    ),
    fields={
        "search_performance_daily": {
            "date": Dsl('parse_date(col("date"), "%Y-%m-%d")'),
            "query": "query",
            "page": "page",
            "country_code": Dsl('col("countryCode")'),
            "device": Dsl(
                'map_values(col("device"), {"desktop": "desktop", "mobile": "mobile", "tablet": "tablet"}, "other")'
            ),
            "clicks": Dsl('cast(col("clicks"), int)'),
            "impressions": Dsl('cast(col("impressions"), int)'),
            "ctr": Dsl('cast(col("ctr"), decimal)'),
            "position": Dsl('cast(col("position"), decimal)'),
        },
    },
    key=("rowKey",),
    min_roles=5,
)

TEMPLATES = (SEARCH_PERFORMANCE,)
STREAMS = frozenset(t.stream for t in TEMPLATES)

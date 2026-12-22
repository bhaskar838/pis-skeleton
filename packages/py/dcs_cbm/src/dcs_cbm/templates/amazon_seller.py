"""Amazon Seller's stream (P4-T7i, ADR-0137): its orders map with no model (plan D9).

Bound to the connector (parser ``amazon_seller``) and the ``orders`` stream, the template reads the columns Bronze
writes from the Orders API's ``searchOrders`` (2026-01-01) records, asked for with their proceeds and fulfilment only.
What it relies on:

* **Money**: the order's grand total (``proceeds.grandTotal``) as decimal text with its currency, made minor units. A
  cancelled order may have no proceeds: its total is empty.
* **Times** are RFC 3339 in UTC (``parse_datetime``); an order is placed when it was created.
* **States** (``fulfillment.fulfillmentStatus``): ``PENDING`` and ``PENDING_AVAILABILITY`` wait for payment or stock,
  ``UNSHIPPED`` is paid and waits to ship, ``PARTIALLY_SHIPPED`` and ``SHIPPED`` are shipped, ``CANCELLED``, and
  ``UNFULFILLABLE`` is other. Paid once it is unshipped or shipped.
* The channel is Amazon unless ``salesChannel.channelName`` says ``NON_AMAZON`` (a multi-channel order). Who fulfils
  it (``AMAZON`` or ``MERCHANT``) and the marketplace stay in ``attributes``; items are the rules' child table.
"""

from __future__ import annotations

from dcs_cbm.templates.format import Dsl, Role, Template, normalise

PARSER = "amazon_seller"
TOTAL = "proceeds.grandTotal"
STATUS = "fulfillment.fulfillmentStatus"


def _role(name: str, *, required: bool = False) -> Role:
    """An SP-API field, by its Bronze column's name."""
    return Role(name, (normalise(name),), required)


def _map(role: str, pairs: dict[str, str], default: str = "other") -> str:
    written = ", ".join(f'"{k}": "{v}"' for k, v in pairs.items())
    return f'map_values(col("{role}"), {{{written}}}, "{default}")'


CURRENCY = f'upper(trim(col("{TOTAL}.currencyCode")))'

ORDERS = Template(
    name="amazon_seller_orders",
    version=1,
    description="Amazon orders: one row per order",
    target="order",
    parser=PARSER,
    stream="orders",
    roles=(
        _role("orderId", required=True),
        _role("createdTime", required=True),
        _role(f"{TOTAL}.amount", required=True),
        _role(f"{TOTAL}.currencyCode", required=True),
        _role(STATUS),
        _role("salesChannel.channelName"),
    ),
    fields={
        "order": {
            "number": "orderId",
            "channel": Dsl(
                _map("salesChannel.channelName", {"AMAZON": "amazon", "NON_AMAZON": "other"}, "amazon")
            ),
            "ordered_at": Dsl('parse_datetime(col("createdTime"), "ISO 8601")'),
            "status": Dsl(
                _map(
                    STATUS,
                    {
                        "PENDING": "pending",
                        "PENDING_AVAILABILITY": "pending",
                        "UNSHIPPED": "paid",
                        "PARTIALLY_SHIPPED": "shipped",
                        "SHIPPED": "shipped",
                        "CANCELLED": "cancelled",
                    },
                )
            ),
            "payment_status": Dsl(
                _map(
                    STATUS,
                    {
                        "PENDING": "pending",
                        "PENDING_AVAILABILITY": "pending",
                        "UNSHIPPED": "paid",
                        "PARTIALLY_SHIPPED": "paid",
                        "SHIPPED": "paid",
                    },
                )
            ),
            "currency": Dsl(CURRENCY),
            "total_minor": Dsl(f'to_minor(cast(col("{TOTAL}.amount"), decimal), {CURRENCY})'),
        },
    },
    key=("orderId",),
    min_roles=4,
)

TEMPLATES = (ORDERS,)
STREAMS = frozenset(t.stream for t in TEMPLATES)

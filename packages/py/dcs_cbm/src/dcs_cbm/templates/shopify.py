"""Shopify's streams (P4-T7h, ADR-0136): a template per stream, so a Shopify sync maps with no model (plan D9).

Each is bound to the connector (parser ``shopify``) and to its stream, and reads the columns Bronze writes from the
GraphQL Admin API's nodes (``totalPriceSet.shopMoney.amount``). What the templates rely on:

* **Money** is decimal text in the shop's currency (``shopMoney``), made minor units in the order's
  ``currencyCode``, which is the shop's.
* **Times** are RFC 3339 in UTC (``parse_datetime``); an order is placed when it was processed (``processedAt``,
  which an import may set earlier than ``createdAt``).
* **States**: an order is cancelled when ``cancelledAt`` is set, fulfilled when ``displayFulfillmentStatus`` says
  so, else as it is paid (``displayFinancialStatus``); its payment status is the financial status. A product is
  active when its ``status`` is ``ACTIVE``.
* A customer's name is its first and last names, else its e-mail, else its ID: names, e-mails and phones come only
  once Shopify approves the app for protected customer data. An order's customer, a product's handle and tags stay
  in ``attributes``.
"""

from __future__ import annotations

from dcs_cbm.templates.format import Dsl, Role, Template, normalise

PARSER = "shopify"
MONEY = "shopMoney.amount"


def _role(name: str, *, required: bool = False) -> Role:
    """A Shopify field, by its Bronze column's name."""
    return Role(name, (normalise(name),), required)


def _at(role: str) -> Dsl:
    return Dsl(f'parse_datetime(col("{role}"), "ISO 8601")')


def _money(bag: str) -> Dsl:
    return Dsl(f'to_minor(cast(col("{bag}.{MONEY}"), decimal), upper(trim(col("currencyCode"))))')


def _map(role: str, pairs: dict[str, str], default: str = "other") -> str:
    written = ", ".join(f'"{k}": "{v}"' for k, v in pairs.items())
    return f'map_values(col("{role}"), {{{written}}}, "{default}")'


PAYMENT = {
    "PAID": "paid",
    "PARTIALLY_PAID": "partially_paid",
    "PENDING": "pending",
    "AUTHORIZED": "pending",
    "REFUNDED": "refunded",
    "PARTIALLY_REFUNDED": "partially_refunded",
    "VOIDED": "failed",
    "EXPIRED": "failed",
}
STANDING = {
    "PAID": "paid",
    "PARTIALLY_REFUNDED": "paid",
    "PARTIALLY_PAID": "confirmed",
    "AUTHORIZED": "confirmed",
    "PENDING": "pending",
    "REFUNDED": "returned",
    "VOIDED": "cancelled",
    "EXPIRED": "cancelled",
}

ORDERS = Template(
    name="shopify_orders",
    version=1,
    description="Shopify orders: one row per order",
    target="order",
    parser=PARSER,
    stream="orders",
    roles=(
        _role("id", required=True),
        _role("name", required=True),
        _role("processedAt", required=True),
        _role("currencyCode", required=True),
        _role(f"totalPriceSet.{MONEY}", required=True),
        _role("displayFinancialStatus"),
        _role("displayFulfillmentStatus"),
        _role("cancelledAt"),
        _role(f"subtotalPriceSet.{MONEY}"),
        _role(f"totalTaxSet.{MONEY}"),
        _role(f"totalDiscountsSet.{MONEY}"),
    ),
    fields={
        "order": {
            "number": "name",
            "channel": Dsl('"shopify"'),
            "ordered_at": _at("processedAt"),
            "status": Dsl(
                'if_(is_null(col("cancelledAt")), '
                'if_(regex_match(col("displayFulfillmentStatus"), "^FULFILLED$"), "fulfilled", '
                f'{_map("displayFinancialStatus", STANDING)}), "cancelled")'
            ),
            "payment_status": Dsl(_map("displayFinancialStatus", PAYMENT)),
            "currency": Dsl('upper(trim(col("currencyCode")))'),
            "subtotal_minor": _money("subtotalPriceSet"),
            "discount_minor": _money("totalDiscountsSet"),
            "tax_minor": _money("totalTaxSet"),
            "total_minor": _money("totalPriceSet"),
        },
    },
    key=("id",),
    min_roles=5,
)

CUSTOMERS = Template(
    name="shopify_customers",
    version=1,
    description="Shopify customers: one row per customer",
    target="party",
    parser=PARSER,
    stream="customers",
    roles=(
        _role("id", required=True),
        _role("createdAt", required=True),
        _role("updatedAt", required=True),
        _role("firstName"),
        _role("lastName"),
        _role("defaultEmailAddress.emailAddress"),
        _role("defaultPhoneNumber.phoneNumber"),
    ),
    fields={
        "party": {
            "name": Dsl(
                'coalesce(nullif(trim(concat(coalesce(col("firstName"), ""), " ", '
                'coalesce(col("lastName"), ""))), ""), col("defaultEmailAddress.emailAddress"), col("id"))'
            ),
            "code": "id",
            "type": Dsl('"b2c"'),
            "email": "defaultEmailAddress.emailAddress",
            "phone_e164": "defaultPhoneNumber.phoneNumber",
            "first_seen_at": _at("createdAt"),
        },
    },
    key=("id",),
    min_roles=3,
)

PRODUCTS = Template(
    name="shopify_products",
    version=1,
    description="Shopify products: one row per product",
    target="product",
    parser=PARSER,
    stream="products",
    roles=(
        _role("id", required=True),
        _role("title", required=True),
        _role("updatedAt", required=True),
        _role("status"),
        _role("productType"),
        _role("vendor"),
    ),
    fields={
        "product": {
            "code": "id",
            "name": "title",
            "kind": Dsl('"goods"'),
            "category": "productType",
            "brand": "vendor",
            "is_active": Dsl('regex_match(col("status"), "^ACTIVE$")'),
        },
    },
    key=("id",),
    min_roles=3,
)

TEMPLATES = (ORDERS, CUSTOMERS, PRODUCTS)
STREAMS = frozenset(t.stream for t in TEMPLATES)

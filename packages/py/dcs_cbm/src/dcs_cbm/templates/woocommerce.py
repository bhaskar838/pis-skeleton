"""WooCommerce's streams (P4-T7h, ADR-0136): a template per stream, so a WooCommerce sync maps with no model (plan D9).

Each is bound to the connector (parser ``woocommerce``) and to its stream, and reads the columns Bronze writes from the
REST API's objects (only the fields the connector asks for). What the templates rely on, from a recorded store:

* **Money** is decimal text in the order's ``currency`` (the store's), made minor units.
* **Times** are the ``_gmt`` fields, written without a zone and meaning UTC (``parse_datetime`` with ``UTC``).
* **States**: an order is ``pending`` (awaiting payment), ``processing`` (paid, to fulfil), ``on-hold``,
  ``completed`` (fulfilled), ``cancelled``, ``refunded`` or ``failed``; it is paid when ``date_paid_gmt`` is set. A
  product is sold when its ``status`` is ``publish``.
* A customer's name is its first and last names, else its e-mail. An order's customer (``customer_id``, 0 for a
  guest) stays in ``attributes``.
"""

from __future__ import annotations

from dcs_cbm.templates.format import Dsl, Role, Template, normalise

PARSER = "woocommerce"


def _role(name: str, *, required: bool = False) -> Role:
    """A WooCommerce field, by its Bronze column's name."""
    return Role(name, (normalise(name),), required)


def _at(role: str) -> Dsl:
    return Dsl(f'parse_datetime(col("{role}"), "ISO 8601", "UTC")')


def _money(role: str) -> Dsl:
    return Dsl(f'to_minor(cast(col("{role}"), decimal), upper(trim(col("currency"))))')


def _map(role: str, pairs: dict[str, str], default: str = "other") -> str:
    written = ", ".join(f'"{k}": "{v}"' for k, v in pairs.items())
    return f'map_values(col("{role}"), {{{written}}}, "{default}")'


STANDING = {
    "pending": "pending",
    "checkout-draft": "pending",
    "on-hold": "pending",
    "processing": "paid",
    "completed": "fulfilled",
    "cancelled": "cancelled",
    "refunded": "returned",
}

ORDERS = Template(
    name="woocommerce_orders",
    version=1,
    description="WooCommerce orders: one row per order",
    target="order",
    parser=PARSER,
    stream="orders",
    roles=(
        _role("id", required=True),
        _role("number", required=True),
        _role("date_created_gmt", required=True),
        _role("currency", required=True),
        _role("total", required=True),
        _role("status"),
        _role("date_paid_gmt"),
        _role("total_tax"),
        _role("discount_total"),
        _role("shipping_total"),
        _role("payment_method_title"),
    ),
    fields={
        "order": {
            "number": "number",
            "channel": Dsl('"woocommerce"'),
            "ordered_at": _at("date_created_gmt"),
            "status": Dsl(_map("status", STANDING)),
            "payment_method": "payment_method_title",
            "payment_status": Dsl(
                'if_(regex_match(col("status"), "^refunded$"), "refunded", '
                'if_(regex_match(col("status"), "^failed$"), "failed", '
                'if_(is_null(col("date_paid_gmt")), "pending", "paid")))'
            ),
            "currency": Dsl('upper(trim(col("currency")))'),
            "discount_minor": _money("discount_total"),
            "tax_minor": _money("total_tax"),
            "shipping_minor": _money("shipping_total"),
            "total_minor": _money("total"),
        },
    },
    key=("id",),
    min_roles=5,
)

CUSTOMERS = Template(
    name="woocommerce_customers",
    version=1,
    description="WooCommerce customers: one row per registered customer",
    target="party",
    parser=PARSER,
    stream="customers",
    roles=(
        _role("id", required=True),
        _role("email", required=True),
        _role("date_created_gmt", required=True),
        _role("first_name"),
        _role("last_name"),
    ),
    fields={
        "party": {
            "name": Dsl(
                'coalesce(nullif(trim(concat(coalesce(col("first_name"), ""), " ", '
                'coalesce(col("last_name"), ""))), ""), col("email"))'
            ),
            "code": "id",
            "type": Dsl('"b2c"'),
            "email": "email",
            "first_seen_at": _at("date_created_gmt"),
        },
    },
    key=("id",),
    min_roles=3,
)

PRODUCTS = Template(
    name="woocommerce_products",
    version=1,
    description="WooCommerce products: one row per product",
    target="product",
    parser=PARSER,
    stream="products",
    roles=(
        _role("id", required=True),
        _role("name", required=True),
        _role("date_modified_gmt", required=True),
        _role("sku"),
        _role("type"),
        _role("status"),
    ),
    fields={
        "product": {
            "code": Dsl('coalesce(nullif(trim(col("sku")), ""), col("id"))'),
            "name": "name",
            "kind": Dsl(
                _map(
                    "type", {"simple": "goods", "variable": "goods", "grouped": "bundle", "external": "goods"}
                )
            ),
            "is_active": Dsl('regex_match(col("status"), "^publish$")'),
        },
    },
    key=("id",),
    min_roles=3,
)

TEMPLATES = (ORDERS, CUSTOMERS, PRODUCTS)
STREAMS = frozenset(t.stream for t in TEMPLATES)

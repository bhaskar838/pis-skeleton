"""Commerce domain (SPEC §6.3): what the business sells and the orders, returns, carts and subscriptions around it."""

from __future__ import annotations

import datetime as dt
import decimal as dec
from typing import Annotated, Literal
from uuid import UUID

from dcs_cbm import model as m
from dcs_cbm.model import CoreEntity, Domain, EntityKind, Pii

DIM, FACT = EntityKind.DIMENSION, EntityKind.FACT
PERIODS = Literal["one_time", "daily", "weekly", "monthly", "quarterly", "half_yearly", "yearly", "other"]


@m.entity(
    "product",
    domain=Domain.COMMERCE,
    kind=DIM,
    label="Product",
    description="Something the business sells: a good, a service or a plan.",
    synonyms=("product", "products", "item", "items", "sku", "catalogue", "catalog", "service", "maal"),
)
class Product(CoreEntity):
    code: Annotated[
        str | None,
        m.text(
            "The product's code or SKU.",
            synonyms=("sku", "product code", "item code", "product id", "item no"),
            semantic="sku",
        ),
    ] = None
    name: Annotated[
        str | None,
        m.text(
            "The product's name.",
            synonyms=("product", "product name", "item", "item name", "title", "description", "particulars"),
            needed=True,
            required=True,
        ),
    ] = None
    kind: Annotated[
        Literal["goods", "service", "digital", "plan", "bundle", "other"] | None,
        m.enum("Goods, a service, a digital product, a plan or a bundle.", synonyms=("type", "product type")),
    ] = None
    category: Annotated[
        str | None,
        m.text("The business's category.", synonyms=("category", "product category", "collection", "group")),
    ] = None
    brand: Annotated[
        str | None, m.text("Brand or maker.", synonyms=("brand", "vendor", "make", "manufacturer"))
    ] = None
    unit: Annotated[
        str | None,
        m.text("Unit it is sold in: piece, kg, box ...", synonyms=("unit", "uom", "unit of measure")),
    ] = None
    hsn_code: Annotated[
        str | None,
        m.text("HSN or SAC code for GST.", synonyms=("hsn", "hsn code", "sac", "hsn/sac", "hs code")),
    ] = None
    tax_rate: Annotated[
        dec.Decimal | None,
        m.decimal(
            "Tax rate as a fraction (0.18 for 18 %).",
            precision=6,
            scale=4,
            synonyms=("gst rate", "tax rate", "gst %"),
        ),
    ] = None
    currency: Annotated[str | None, m.currency("Currency of the prices.", synonyms=("currency",))] = None
    price_minor: Annotated[
        int | None,
        m.money(
            "List price, in minor units.",
            synonyms=("price", "mrp", "selling price", "rate", "sale price"),
            needed=True,
        ),
    ] = None
    cost_minor: Annotated[
        int | None,
        m.money(
            "What it costs the business, in minor units.", synonyms=("cost", "cost price", "purchase price")
        ),
    ] = None
    is_active: Annotated[
        bool | None, m.boolean("Still sold.", synonyms=("active", "status", "published", "enabled"))
    ] = None


@m.entity(
    "product_variant",
    domain=Domain.COMMERCE,
    kind=DIM,
    label="Product variant",
    description="One sellable version of a product: a size, a colour, a pack.",
    synonyms=("variant", "variants", "size", "colour", "pack size", "option"),
)
class ProductVariant(CoreEntity):
    product_id: Annotated[UUID | None, m.ref("product", "The product.", needed=True, required=True)] = None
    sku: Annotated[
        str | None,
        m.text(
            "The variant's SKU.", synonyms=("sku", "variant sku", "variant id"), needed=True, semantic="sku"
        ),
    ] = None
    title: Annotated[
        str | None,
        m.text(
            "The variant's name: its option values.", synonyms=("variant", "variant title", "option", "size")
        ),
    ] = None
    barcode: Annotated[
        str | None, m.text("Barcode (EAN, UPC, GTIN).", synonyms=("barcode", "ean", "upc", "gtin"))
    ] = None
    currency: Annotated[str | None, m.currency("Currency of the prices.", synonyms=("currency",))] = None
    price_minor: Annotated[
        int | None, m.money("Price, in minor units.", synonyms=("price", "variant price", "mrp"), needed=True)
    ] = None
    compare_at_price_minor: Annotated[
        int | None,
        m.money(
            "The struck-through price, in minor units.", synonyms=("compare at price", "mrp", "list price")
        ),
    ] = None
    weight_grams: Annotated[
        dec.Decimal | None, m.decimal("Weight in grams.", precision=12, scale=3, synonyms=("weight", "grams"))
    ] = None
    is_active: Annotated[bool | None, m.boolean("Still sold.", synonyms=("active", "available"))] = None


@m.entity(
    "price_list",
    domain=Domain.COMMERCE,
    kind=DIM,
    label="Price list entry",
    description="A price for a product in a named price list: wholesale, a customer's own rates, a season's prices.",
    synonyms=("price list", "rate list", "rate card", "tariff", "price"),
)
class PriceList(CoreEntity):
    name: Annotated[
        str | None,
        m.text("The price list's name.", synonyms=("price list", "list", "rate card", "tier"), needed=True),
    ] = None
    product_id: Annotated[UUID | None, m.ref("product", "The product.", needed=True)] = None
    product_variant_id: Annotated[UUID | None, m.ref("product_variant", "The variant.")] = None
    party_id: Annotated[UUID | None, m.ref("party", "The customer, for a customer's own price.")] = None
    currency: Annotated[str | None, m.currency("Currency of the price.", synonyms=("currency",))] = None
    price_minor: Annotated[
        int | None,
        m.money(
            "The price, in minor units.",
            synonyms=("price", "rate", "amount", "dar"),
            needed=True,
            required=True,
        ),
    ] = None
    min_quantity: Annotated[
        dec.Decimal | None,
        m.decimal(
            "Least quantity the price applies to.",
            precision=18,
            scale=4,
            synonyms=("min qty", "moq", "from qty"),
        ),
    ] = None
    effective_from: Annotated[
        dt.date | None, m.date("First day of the price.", synonyms=("from", "effective from", "w.e.f."))
    ] = None
    effective_to: Annotated[
        dt.date | None, m.date("Last day of the price.", synonyms=("to", "effective to", "till"))
    ] = None


@m.entity(
    "order",
    domain=Domain.COMMERCE,
    kind=FACT,
    label="Order",
    description="A customer's order: who, through which channel, when, and its totals.",
    synonyms=("order", "orders", "sales order", "purchase", "booking", "transaction"),
)
class Order(CoreEntity):
    number: Annotated[
        str | None,
        m.text("The order's number.", synonyms=("order id", "order no", "order number", "name"), needed=True),
    ] = None
    party_id: Annotated[UUID | None, m.ref("party", "The customer.", synonyms=("customer",), needed=True)] = (
        None
    )
    person_id: Annotated[UUID | None, m.ref("person", "The buyer.")] = None
    location_id: Annotated[UUID | None, m.ref("location", "The store or warehouse.")] = None
    campaign_id: Annotated[UUID | None, m.ref("campaign", "The campaign credited with the order.")] = None
    channel: Annotated[
        str | None,
        m.text(
            "Where it was placed: website, marketplace, store, app, WhatsApp ...",
            synonyms=("channel", "source", "sales channel", "marketplace", "platform"),
            needed=True,
        ),
    ] = None
    status: Annotated[
        Literal[
            "pending",
            "confirmed",
            "paid",
            "fulfilled",
            "shipped",
            "delivered",
            "cancelled",
            "returned",
            "other",
        ]
        | None,
        m.enum(
            "Where the order stands.", synonyms=("status", "order status", "fulfillment status"), needed=True
        ),
    ] = None
    ordered_at: Annotated[
        dt.datetime | None,
        m.timestamp(
            "When it was placed.",
            synonyms=("order date", "created at", "date", "placed at"),
            needed=True,
            required=True,
        ),
    ] = None
    payment_method: Annotated[
        str | None,
        m.text("How it was paid.", synonyms=("payment method", "payment mode", "gateway", "cod/prepaid")),
    ] = None
    payment_status: Annotated[
        Literal["pending", "paid", "partially_paid", "refunded", "partially_refunded", "failed", "other"]
        | None,
        m.enum("Whether it is paid.", synonyms=("payment status", "financial status")),
    ] = None
    coupon_code: Annotated[
        str | None, m.text("Discount code used.", synonyms=("coupon", "discount code", "promo code"))
    ] = None
    currency: Annotated[str | None, m.currency("Currency of the totals.", synonyms=("currency",))] = None
    subtotal_minor: Annotated[
        int | None,
        m.money("Total of the lines, in minor units.", synonyms=("subtotal", "sub total", "item total")),
    ] = None
    discount_minor: Annotated[
        int | None, m.money("Discount, in minor units.", synonyms=("discount", "discount amount"))
    ] = None
    tax_minor: Annotated[int | None, m.money("Tax, in minor units.", synonyms=("tax", "taxes", "gst"))] = None
    shipping_minor: Annotated[
        int | None,
        m.money("Shipping charged, in minor units.", synonyms=("shipping", "delivery charge", "freight")),
    ] = None
    total_minor: Annotated[
        int | None,
        m.money(
            "Grand total, in minor units.",
            synonyms=("total", "grand total", "order total", "order value"),
            needed=True,
        ),
    ] = None
    ship_city: Annotated[
        str | None, m.text("Delivery city.", synonyms=("shipping city", "city"), semantic="city")
    ] = None
    ship_state: Annotated[
        str | None, m.text("Delivery state.", synonyms=("shipping province", "state"), semantic="state")
    ] = None
    ship_country_code: Annotated[
        str | None, m.country("Delivery country.", synonyms=("shipping country",))
    ] = None


@m.entity(
    "order_line",
    domain=Domain.COMMERCE,
    kind=FACT,
    label="Order line",
    description="One product on an order: how many, at what price.",
    synonyms=("order line", "line item", "line items", "order item"),
)
class OrderLine(CoreEntity):
    order_id: Annotated[UUID | None, m.ref("order", "The order.", needed=True, required=True)] = None
    line_no: Annotated[
        int | None, m.integer("The line's number on the order.", synonyms=("line", "line no", "sr no"))
    ] = None
    product_id: Annotated[UUID | None, m.ref("product", "The product.", needed=True)] = None
    product_variant_id: Annotated[UUID | None, m.ref("product_variant", "The variant.")] = None
    sku: Annotated[
        str | None,
        m.text("SKU as written on the line.", synonyms=("sku", "lineitem sku", "item code"), semantic="sku"),
    ] = None
    description: Annotated[
        str | None,
        m.text("The line's text.", synonyms=("lineitem name", "item", "product name", "description")),
    ] = None
    quantity: Annotated[
        dec.Decimal | None,
        m.decimal(
            "Quantity.",
            precision=18,
            scale=4,
            synonyms=("quantity", "qty", "lineitem quantity", "units"),
            needed=True,
        ),
    ] = None
    tax_rate: Annotated[
        dec.Decimal | None,
        m.decimal("Tax rate as a fraction.", precision=6, scale=4, synonyms=("gst rate", "tax rate")),
    ] = None
    currency: Annotated[str | None, m.currency("Currency of the amounts.", synonyms=("currency",))] = None
    unit_price_minor: Annotated[
        int | None,
        m.money(
            "Price per unit, in minor units.", synonyms=("price", "lineitem price", "rate", "unit price")
        ),
    ] = None
    discount_minor: Annotated[
        int | None, m.money("Discount on the line, in minor units.", synonyms=("discount",))
    ] = None
    tax_minor: Annotated[int | None, m.money("Tax on the line, in minor units.", synonyms=("tax", "gst"))] = (
        None
    )
    total_minor: Annotated[
        int | None,
        m.money("The line's total, in minor units.", synonyms=("total", "line total", "amount"), needed=True),
    ] = None


@m.entity(
    "return",
    domain=Domain.COMMERCE,
    kind=FACT,
    label="Return",
    description="A customer sending back what they bought, and what they got for it.",
    synonyms=("return", "returns", "rto", "return request", "exchange"),
)
class Return(CoreEntity):
    number: Annotated[
        str | None, m.text("The return's number.", synonyms=("return id", "return no", "rma"))
    ] = None
    order_id: Annotated[UUID | None, m.ref("order", "The order.", needed=True)] = None
    order_line_id: Annotated[UUID | None, m.ref("order_line", "The order line.")] = None
    party_id: Annotated[UUID | None, m.ref("party", "The customer.")] = None
    requested_at: Annotated[
        dt.datetime | None,
        m.timestamp("When it was asked for.", synonyms=("return date", "requested on", "date"), needed=True),
    ] = None
    status: Annotated[
        Literal["requested", "approved", "received", "refunded", "rejected", "cancelled", "other"] | None,
        m.enum("Where the return stands.", synonyms=("status", "return status")),
    ] = None
    reason: Annotated[
        str | None,
        m.text("Why, as the customer put it.", synonyms=("reason", "return reason", "comments"), pii=Pii.PII),
    ] = None
    resolution: Annotated[
        Literal["refund", "exchange", "store_credit", "repair", "none", "other"] | None,
        m.enum("What the customer got.", synonyms=("resolution", "refund type")),
    ] = None
    quantity: Annotated[
        dec.Decimal | None,
        m.decimal("Quantity returned.", precision=18, scale=4, synonyms=("quantity", "qty")),
    ] = None
    currency: Annotated[str | None, m.currency("Currency of the refund.", synonyms=("currency",))] = None
    refund_minor: Annotated[
        int | None,
        m.money("Refunded, in minor units.", synonyms=("refund", "refund amount", "amount"), needed=True),
    ] = None


@m.entity(
    "cart",
    domain=Domain.COMMERCE,
    kind=FACT,
    label="Cart",
    description="A shopping cart, mostly the abandoned ones a store exports, and whether it was recovered.",
    synonyms=("cart", "abandoned cart", "checkout", "abandoned checkout", "basket"),
)
class Cart(CoreEntity):
    code: Annotated[
        str | None, m.text("The cart's ID in the source.", synonyms=("cart id", "checkout id", "token"))
    ] = None
    person_id: Annotated[UUID | None, m.ref("person", "The shopper.")] = None
    party_id: Annotated[UUID | None, m.ref("party", "The customer account.")] = None
    status: Annotated[
        Literal["active", "abandoned", "recovered", "converted", "expired", "other"] | None,
        m.enum("Where the cart stands.", synonyms=("status", "recovery status"), needed=True),
    ] = None
    abandoned_at: Annotated[
        dt.datetime | None,
        m.timestamp("When it was left.", synonyms=("abandoned at", "abandoned on", "date"), needed=True),
    ] = None
    items: Annotated[int | None, m.integer("Items in it.", synonyms=("items", "item count", "quantity"))] = (
        None
    )
    recovered_order_id: Annotated[UUID | None, m.ref("order", "The order it became.")] = None
    currency: Annotated[str | None, m.currency("Currency of the total.", synonyms=("currency",))] = None
    total_minor: Annotated[
        int | None,
        m.money("Its value, in minor units.", synonyms=("total", "cart value", "amount"), needed=True),
    ] = None


@m.entity(
    "subscription",
    domain=Domain.COMMERCE,
    kind=DIM,
    label="Subscription",
    description="A recurring plan a customer pays for: software, a box, a service contract.",
    synonyms=("subscription", "subscriptions", "recurring plan", "plan", "contract", "retainer"),
)
class Subscription(CoreEntity):
    code: Annotated[str | None, m.text("Its ID in the source.", synonyms=("subscription id",))] = None
    party_id: Annotated[UUID | None, m.ref("party", "The customer.", needed=True)] = None
    person_id: Annotated[UUID | None, m.ref("person", "The subscriber.")] = None
    product_id: Annotated[UUID | None, m.ref("product", "The plan's product.")] = None
    plan_name: Annotated[
        str | None, m.text("The plan.", synonyms=("plan", "plan name", "package"), needed=True)
    ] = None
    status: Annotated[
        Literal["trial", "active", "paused", "past_due", "cancelled", "expired", "other"] | None,
        m.enum("Where it stands.", synonyms=("status", "subscription status"), needed=True),
    ] = None
    started_on: Annotated[
        dt.date | None, m.date("First day.", synonyms=("start date", "started", "since"), needed=True)
    ] = None
    current_period_end: Annotated[
        dt.date | None,
        m.date("End of the period paid for.", synonyms=("renewal date", "next billing date", "expiry")),
    ] = None
    cancelled_on: Annotated[
        dt.date | None, m.date("When it was cancelled.", synonyms=("cancelled on", "churn date"))
    ] = None
    billing_period: Annotated[
        PERIODS | None,
        m.enum("How often it is charged.", synonyms=("billing cycle", "interval", "frequency")),
    ] = None
    quantity: Annotated[int | None, m.integer("Seats or units.", synonyms=("quantity", "seats", "units"))] = (
        None
    )
    currency: Annotated[str | None, m.currency("Currency of the price.", synonyms=("currency",))] = None
    price_minor: Annotated[
        int | None,
        m.money("Price per period, in minor units.", synonyms=("price", "amount", "fee", "mrr"), needed=True),
    ] = None


@m.entity(
    "subscription_event",
    domain=Domain.COMMERCE,
    kind=FACT,
    label="Subscription event",
    description="A change to a subscription: started, renewed, upgraded, paused, cancelled, a failed payment.",
    synonyms=("subscription event", "renewal", "upgrade", "downgrade", "churn", "cancellation"),
)
class SubscriptionEvent(CoreEntity):
    subscription_id: Annotated[
        UUID | None, m.ref("subscription", "The subscription.", needed=True, required=True)
    ] = None
    event_type: Annotated[
        Literal[
            "created",
            "renewed",
            "upgraded",
            "downgraded",
            "paused",
            "resumed",
            "cancelled",
            "payment_failed",
            "reactivated",
            "other",
        ]
        | None,
        m.enum("What happened.", synonyms=("event", "event type", "action"), needed=True),
    ] = None
    occurred_at: Annotated[
        dt.datetime | None, m.timestamp("When.", synonyms=("date", "event date", "timestamp"), needed=True)
    ] = None
    currency: Annotated[str | None, m.currency("Currency of the change.", synonyms=("currency",))] = None
    price_change_minor: Annotated[
        int | None,
        m.money(
            "Change in the price per period, in minor units (negative for a drop).",
            synonyms=("mrr change", "delta"),
        ),
    ] = None

"""Operations domain (SPEC §6.3): where the business runs, memberships, stock and purchasing, shipments and
bookings."""

from __future__ import annotations

import datetime as dt
import decimal as dec
from typing import Annotated, Literal
from uuid import UUID

from dcs_cbm import model as m
from dcs_cbm.model import CoreEntity, Domain, EntityKind


@m.entity(
    "location",
    domain=Domain.OPERATIONS,
    kind=EntityKind.DIMENSION,
    label="Location",
    description="A place where the business operates: a branch, store, warehouse, office, clinic or studio.",
    synonyms=("branch", "store", "outlet", "shop", "warehouse", "godown", "centre", "site"),
)
class Location(CoreEntity):
    name: Annotated[
        str | None,
        m.text(
            "The location's name.",
            synonyms=("branch name", "store name", "outlet", "location", "centre name", "branch"),
            needed=True,
            required=True,
        ),
    ] = None
    code: Annotated[
        str | None,
        m.text(
            "The location's code in the source system.", synonyms=("branch code", "store code", "location id")
        ),
    ] = None
    kind: Annotated[
        Literal["branch", "store", "warehouse", "office", "clinic", "studio", "factory", "online", "other"]
        | None,
        m.enum("What kind of place it is.", synonyms=("location type", "type"), needed=True),
    ] = None
    status: Annotated[
        Literal["active", "temporarily_closed", "closed", "planned"] | None,
        m.enum("Whether the location is open.", synonyms=("status", "open"), needed=True),
    ] = None
    parent_location_id: Annotated[
        UUID | None,
        m.ref("location", "The location this one belongs to (a store's region or a warehouse's site)."),
    ] = None
    city: Annotated[
        str | None, m.text("City or town.", synonyms=("city", "town"), needed=True, semantic="city")
    ] = None
    state: Annotated[str | None, m.text("State or province.", synonyms=("state",), semantic="state")] = None
    postal_code: Annotated[
        str | None, m.text("PIN or postal code.", synonyms=("pin", "pincode", "zip"), semantic="pin_code")
    ] = None
    country_code: Annotated[str | None, m.country("Country.", synonyms=("country",))] = None
    timezone: Annotated[
        str | None,
        m.text(
            "IANA time zone (Asia/Kolkata).", synonyms=("timezone", "time zone", "tz"), semantic="timezone"
        ),
    ] = None
    opened_on: Annotated[
        dt.date | None,
        m.date(
            "The day the location opened.",
            synonyms=("opened on", "opening date", "launch date", "start date"),
        ),
    ] = None
    closed_on: Annotated[
        dt.date | None, m.date("The day the location closed.", synonyms=("closed on", "closing date"))
    ] = None


@m.entity(
    "membership",
    domain=Domain.OPERATIONS,
    kind=EntityKind.DIMENSION,
    label="Membership",
    description=(
        "A member's plan at a gym, club, school or other membership business: which plan, from when to when, at "
        "what fee."
    ),
    synonyms=("membership", "member", "subscription plan", "package", "enrolment", "plan"),
)
class Membership(CoreEntity):
    party_id: Annotated[UUID | None, m.ref("party", "The customer account that holds the membership.")] = None
    person_id: Annotated[UUID | None, m.ref("person", "The member.", needed=True)] = None
    location_id: Annotated[UUID | None, m.ref("location", "The member's home location.")] = None
    member_code: Annotated[
        str | None,
        m.text(
            "The membership or card number.",
            synonyms=("member id", "membership no", "member no", "card no", "enrolment no"),
        ),
    ] = None
    plan_name: Annotated[
        str | None,
        m.text(
            "The plan or package name.",
            synonyms=("plan", "package", "membership type", "plan name", "scheme"),
            needed=True,
        ),
    ] = None
    plan_code: Annotated[str | None, m.text("The plan's code.", synonyms=("plan code", "package code"))] = (
        None
    )
    status: Annotated[
        Literal["active", "frozen", "expired", "cancelled", "pending", "other"] | None,
        m.enum("The membership's state.", synonyms=("status", "membership status"), needed=True),
    ] = None
    start_date: Annotated[
        dt.date | None,
        m.date(
            "First day of the membership.",
            synonyms=("start date", "joined", "joining date", "from", "valid from", "doj", "admission date"),
            needed=True,
        ),
    ] = None
    end_date: Annotated[
        dt.date | None,
        m.date(
            "Last day of the membership.",
            synonyms=("end date", "expiry", "expiry date", "valid till", "valid to", "renewal date"),
            needed=True,
        ),
    ] = None
    cancelled_on: Annotated[
        dt.date | None,
        m.date("The day the membership was cancelled.", synonyms=("cancelled on", "cancel date")),
    ] = None
    auto_renew: Annotated[
        bool | None, m.boolean("Renews by itself at the end date.", synonyms=("auto renew", "autopay"))
    ] = None
    billing_period: Annotated[
        Literal["one_time", "daily", "weekly", "monthly", "quarterly", "half_yearly", "yearly", "other"]
        | None,
        m.enum("How often the fee is charged.", synonyms=("duration", "billing cycle", "tenure", "period")),
    ] = None
    currency: Annotated[
        str | None, m.currency("Currency of the fee and discount.", synonyms=("currency",))
    ] = None
    fee_minor: Annotated[
        int | None,
        m.money(
            "The fee per billing period, in minor units.",
            synonyms=("fee", "fees", "amount", "price", "plan amount", "membership fee", "rs", "amt"),
            needed=True,
        ),
    ] = None
    discount_minor: Annotated[
        int | None,
        m.money("Discount given on the fee, in minor units.", synonyms=("discount", "concession", "offer")),
    ] = None
    sessions_included: Annotated[
        int | None,
        m.integer("Sessions or visits the plan includes.", synonyms=("sessions", "visits", "classes")),
    ] = None
    sessions_used: Annotated[
        int | None,
        m.integer("Sessions or visits used so far.", synonyms=("sessions used", "visits used", "attended")),
    ] = None
    channel: Annotated[
        str | None,
        m.text(
            "Where it was sold: walk-in, website, app or a partner.",
            synonyms=("channel", "source", "sold via"),
        ),
    ] = None


@m.entity(
    "inventory_item",
    domain=Domain.OPERATIONS,
    kind=EntityKind.DIMENSION,
    label="Inventory item",
    description="An item the business keeps in stock: the stock-keeping record behind a product or a raw material.",
    synonyms=("inventory", "stock item", "item master", "stock", "raw material", "maal"),
)
class InventoryItem(CoreEntity):
    sku: Annotated[
        str | None,
        m.text("The item's code.", synonyms=("sku", "item code", "stock code", "part no"), semantic="sku"),
    ] = None
    name: Annotated[
        str | None,
        m.text(
            "The item's name.",
            synonyms=("item", "item name", "product", "description"),
            needed=True,
            required=True,
        ),
    ] = None
    product_id: Annotated[UUID | None, m.ref("product", "The product it is sold as.")] = None
    product_variant_id: Annotated[UUID | None, m.ref("product_variant", "The variant it is sold as.")] = None
    category: Annotated[
        str | None, m.text("Stock group or category.", synonyms=("category", "stock group", "group"))
    ] = None
    unit: Annotated[str | None, m.text("Unit it is counted in.", synonyms=("unit", "uom"))] = None
    reorder_level: Annotated[
        dec.Decimal | None,
        m.decimal(
            "Stock at which to reorder.",
            precision=18,
            scale=4,
            synonyms=("reorder level", "min stock", "reorder point"),
        ),
    ] = None
    currency: Annotated[str | None, m.currency("Currency of the cost.", synonyms=("currency",))] = None
    unit_cost_minor: Annotated[
        int | None,
        m.money("Cost per unit, in minor units.", synonyms=("cost", "rate", "unit cost", "purchase rate")),
    ] = None


@m.entity(
    "stock_level_daily",
    domain=Domain.OPERATIONS,
    kind=EntityKind.FACT,
    label="Daily stock level",
    description="How much of an item was in stock at a location at the end of a day (a stock snapshot).",
    synonyms=("stock level", "stock report", "inventory snapshot", "closing stock", "stock summary"),
)
class StockLevelDaily(CoreEntity):
    date: Annotated[
        dt.date | None,
        m.date("The day.", synonyms=("date", "as of", "as on", "snapshot date"), needed=True, required=True),
    ] = None
    inventory_item_id: Annotated[
        UUID | None, m.ref("inventory_item", "The item.", needed=True, required=True)
    ] = None
    location_id: Annotated[
        UUID | None, m.ref("location", "The location.", synonyms=("warehouse", "godown", "store"))
    ] = None
    on_hand: Annotated[
        dec.Decimal | None,
        m.decimal(
            "Quantity on hand.",
            precision=18,
            scale=4,
            synonyms=("on hand", "stock", "qty", "closing qty", "available"),
            needed=True,
        ),
    ] = None
    reserved: Annotated[
        dec.Decimal | None,
        m.decimal("Quantity held for orders.", precision=18, scale=4, synonyms=("reserved", "committed")),
    ] = None
    currency: Annotated[str | None, m.currency("Currency of the value.", synonyms=("currency",))] = None
    value_minor: Annotated[
        int | None,
        m.money("Value of the stock, in minor units.", synonyms=("value", "stock value", "closing value")),
    ] = None


@m.entity(
    "stock_movement",
    domain=Domain.OPERATIONS,
    kind=EntityKind.FACT,
    label="Stock movement",
    description="Stock coming in or going out: a receipt, a sale, a transfer, an adjustment.",
    synonyms=("stock movement", "stock ledger", "stock journal", "inward", "outward", "grn"),
)
class StockMovement(CoreEntity):
    inventory_item_id: Annotated[
        UUID | None, m.ref("inventory_item", "The item.", needed=True, required=True)
    ] = None
    location_id: Annotated[UUID | None, m.ref("location", "The location.")] = None
    moved_at: Annotated[
        dt.datetime | None,
        m.timestamp("When.", synonyms=("date", "movement date", "txn date"), needed=True, required=True),
    ] = None
    kind: Annotated[
        Literal[
            "receipt",
            "issue",
            "sale",
            "return",
            "transfer_in",
            "transfer_out",
            "adjustment",
            "production",
            "other",
        ]
        | None,
        m.enum("What kind of movement.", synonyms=("type", "movement type", "voucher type"), needed=True),
    ] = None
    quantity: Annotated[
        dec.Decimal | None,
        m.decimal(
            "Quantity, positive in and negative out.",
            precision=18,
            scale=4,
            synonyms=("quantity", "qty", "inward qty", "outward qty"),
            needed=True,
        ),
    ] = None
    reference: Annotated[
        str | None,
        m.text("The document behind it.", synonyms=("reference", "voucher no", "grn no", "ref no")),
    ] = None
    order_id: Annotated[UUID | None, m.ref("order", "The order, for a sale.")] = None
    purchase_order_id: Annotated[
        UUID | None, m.ref("purchase_order", "The purchase order, for a receipt.")
    ] = None
    currency: Annotated[str | None, m.currency("Currency of the cost.", synonyms=("currency",))] = None
    unit_cost_minor: Annotated[
        int | None, m.money("Cost per unit, in minor units.", synonyms=("rate", "cost"))
    ] = None


@m.entity(
    "purchase_order",
    domain=Domain.OPERATIONS,
    kind=EntityKind.FACT,
    label="Purchase order",
    description="An order the business placed with a vendor.",
    synonyms=("purchase order", "purchase orders", "po", "indent"),
)
class PurchaseOrder(CoreEntity):
    number: Annotated[
        str | None, m.text("The PO number.", synonyms=("po no", "po number", "order no"), needed=True)
    ] = None
    party_id: Annotated[
        UUID | None, m.ref("party", "The vendor.", synonyms=("vendor", "supplier"), needed=True)
    ] = None
    location_id: Annotated[UUID | None, m.ref("location", "Where it is delivered.")] = None
    ordered_on: Annotated[
        dt.date | None,
        m.date("The PO date.", synonyms=("po date", "date", "order date"), needed=True, required=True),
    ] = None
    expected_on: Annotated[
        dt.date | None, m.date("Expected delivery.", synonyms=("delivery date", "expected date", "eta"))
    ] = None
    status: Annotated[
        Literal["draft", "sent", "partially_received", "received", "cancelled", "closed", "other"] | None,
        m.enum("Where it stands.", synonyms=("status",), needed=True),
    ] = None
    currency: Annotated[str | None, m.currency("Currency of the amounts.", synonyms=("currency",))] = None
    tax_minor: Annotated[int | None, m.money("Tax, in minor units.", synonyms=("tax", "gst"))] = None
    total_minor: Annotated[
        int | None,
        m.money("The total, in minor units.", synonyms=("total", "amount", "po value"), needed=True),
    ] = None


@m.entity(
    "purchase_order_line",
    domain=Domain.OPERATIONS,
    kind=EntityKind.FACT,
    label="Purchase order line",
    description="One item on a purchase order, with how much has arrived.",
    synonyms=("po line", "purchase order line", "po item"),
)
class PurchaseOrderLine(CoreEntity):
    purchase_order_id: Annotated[
        UUID | None, m.ref("purchase_order", "The purchase order.", needed=True, required=True)
    ] = None
    line_no: Annotated[int | None, m.integer("The line's number.", synonyms=("line", "sr no"))] = None
    product_id: Annotated[UUID | None, m.ref("product", "The product.")] = None
    inventory_item_id: Annotated[UUID | None, m.ref("inventory_item", "The stock item.")] = None
    description: Annotated[
        str | None, m.text("The line's text.", synonyms=("description", "item", "particulars"))
    ] = None
    quantity: Annotated[
        dec.Decimal | None,
        m.decimal(
            "Quantity ordered.",
            precision=18,
            scale=4,
            synonyms=("quantity", "qty", "ordered qty"),
            needed=True,
        ),
    ] = None
    received_quantity: Annotated[
        dec.Decimal | None,
        m.decimal("Quantity received.", precision=18, scale=4, synonyms=("received", "received qty")),
    ] = None
    currency: Annotated[str | None, m.currency("Currency of the amounts.", synonyms=("currency",))] = None
    unit_price_minor: Annotated[
        int | None, m.money("Price per unit, in minor units.", synonyms=("rate", "price"))
    ] = None
    total_minor: Annotated[
        int | None, m.money("The line's total, in minor units.", synonyms=("amount", "total"))
    ] = None


@m.entity(
    "shipment",
    domain=Domain.OPERATIONS,
    kind=EntityKind.FACT,
    label="Shipment",
    description="A parcel or consignment sent to a customer: carrier, tracking, delivery, cost.",
    synonyms=("shipment", "shipments", "consignment", "delivery", "awb", "courier", "dispatch"),
)
class Shipment(CoreEntity):
    order_id: Annotated[
        UUID | None,
        m.ref("order", "The order shipped.", synonyms=("order id", "channel order id"), needed=True),
    ] = None
    tracking_number: Annotated[
        str | None,
        m.text(
            "Tracking or AWB number.",
            synonyms=("awb", "awb code", "tracking id", "tracking number", "docket no"),
        ),
    ] = None
    carrier: Annotated[
        str | None,
        m.text(
            "The courier.",
            synonyms=("courier", "carrier", "courier company", "logistics partner"),
            needed=True,
        ),
    ] = None
    status: Annotated[
        Literal[
            "created",
            "picked_up",
            "in_transit",
            "out_for_delivery",
            "delivered",
            "rto",
            "returned",
            "lost",
            "cancelled",
            "other",
        ]
        | None,
        m.enum("Where it stands.", synonyms=("status", "shipment status", "delivery status"), needed=True),
    ] = None
    shipped_at: Annotated[
        dt.datetime | None,
        m.timestamp("When it left.", synonyms=("shipped date", "pickup date", "dispatched on"), needed=True),
    ] = None
    delivered_at: Annotated[
        dt.datetime | None,
        m.timestamp("When it arrived.", synonyms=("delivered date", "delivery date"), needed=True),
    ] = None
    payment_mode: Annotated[
        Literal["prepaid", "cod", "other"] | None,
        m.enum("Prepaid or cash on delivery.", synonyms=("payment mode", "cod/prepaid", "payment method")),
    ] = None
    destination_city: Annotated[
        str | None, m.text("Delivery city.", synonyms=("city", "destination city"), semantic="city")
    ] = None
    destination_state: Annotated[
        str | None, m.text("Delivery state.", synonyms=("state", "destination state"), semantic="state")
    ] = None
    weight_grams: Annotated[
        dec.Decimal | None,
        m.decimal("Weight charged, in grams.", precision=12, scale=3, synonyms=("weight", "charged weight")),
    ] = None
    currency: Annotated[str | None, m.currency("Currency of the amounts.", synonyms=("currency",))] = None
    shipping_cost_minor: Annotated[
        int | None,
        m.money(
            "What shipping cost the business, in minor units.",
            synonyms=("freight", "shipping charges", "courier charges"),
        ),
    ] = None
    cod_amount_minor: Annotated[
        int | None, m.money("Cash to collect on delivery, in minor units.", synonyms=("cod amount", "cod"))
    ] = None


@m.entity(
    "booking",
    domain=Domain.OPERATIONS,
    kind=EntityKind.FACT,
    label="Booking or appointment",
    description="A booked or recorded visit at a service business: an appointment, a class booking, a check-in.",
    synonyms=(
        "booking",
        "appointment",
        "appointments",
        "class booking",
        "check-in",
        "checkins",
        "visit",
        "reservation",
    ),
)
class Booking(CoreEntity):
    code: Annotated[
        str | None, m.text("Its ID in the source.", synonyms=("booking id", "appointment id"))
    ] = None
    kind: Annotated[
        Literal["appointment", "class", "reservation", "visit", "other"] | None,
        m.enum("Appointment, class, reservation or a recorded visit.", synonyms=("type", "booking type")),
    ] = None
    person_id: Annotated[
        UUID | None,
        m.ref("person", "The customer or member.", synonyms=("member", "client", "patient"), needed=True),
    ] = None
    party_id: Annotated[UUID | None, m.ref("party", "The customer account.")] = None
    membership_id: Annotated[UUID | None, m.ref("membership", "The membership used.")] = None
    employee_id: Annotated[
        UUID | None, m.ref("employee", "Who serves it.", synonyms=("trainer", "doctor", "stylist", "staff"))
    ] = None
    location_id: Annotated[
        UUID | None, m.ref("location", "Where.", synonyms=("branch", "studio", "clinic"))
    ] = None
    service: Annotated[
        str | None, m.text("The service or class.", synonyms=("service", "class", "treatment", "session"))
    ] = None
    starts_at: Annotated[
        dt.datetime | None,
        m.timestamp(
            "When it starts, or when the visit was recorded.",
            synonyms=("date", "time", "start time", "slot", "check in time"),
            needed=True,
            required=True,
        ),
    ] = None
    ends_at: Annotated[
        dt.datetime | None, m.timestamp("When it ends.", synonyms=("end time", "check out time"))
    ] = None
    status: Annotated[
        Literal["booked", "confirmed", "attended", "no_show", "cancelled", "rescheduled", "other"] | None,
        m.enum("Where it stands.", synonyms=("status", "attendance", "entry"), needed=True),
    ] = None
    channel: Annotated[
        str | None, m.text("How it was booked.", synonyms=("channel", "source", "booked via"))
    ] = None
    currency: Annotated[str | None, m.currency("Currency of the price.", synonyms=("currency",))] = None
    price_minor: Annotated[
        int | None, m.money("Price, in minor units.", synonyms=("price", "fee", "amount"))
    ] = None

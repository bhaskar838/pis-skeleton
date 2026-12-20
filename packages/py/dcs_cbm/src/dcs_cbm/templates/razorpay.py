"""Razorpay's streams (P4-T7a, ADR-0119): a template per stream, so a Razorpay sync maps with no model (plan D9).

Each is bound to the connector (parser ``razorpay``) and to its stream, and reads Razorpay's field names as Bronze
writes them (``acquirer_data.rrn``). What the templates rely on:

* **Amounts** are integers in the currency's smallest unit (paise), which is what a ``_minor`` field holds: they are
  read as written, never multiplied. A payment's ``fee`` is what Razorpay charged, its GST included, and ``tax`` is
  that GST (the same for a settlement's ``fees`` and ``tax``).
* **Times** are Unix seconds (``from_unix``). A day (an invoice's date, a settlement's) is the day in India, where
  Razorpay's accounts are (``local_date``, Asia/Kolkata).
* **Statuses** are mapped to the CBM's words; one Razorpay does not document is ``other``.
* **Links between streams** (a payment's order, a refund's payment, an invoice's customer) stay in ``attributes``
  with the vendor's IDs: a spec writes references only to the records it creates (P7 links the rest).

Child tables (an invoice's ``line_items``) have no template: their rows name their parent by row number, which a
spec cannot turn into a reference, so the rules and the reviewer map them.
"""

from __future__ import annotations

from dcs_cbm.templates.format import Dsl, Role, Template, normalise

PARSER = "razorpay"
ZONE = "Asia/Kolkata"


def _role(name: str, *, required: bool = False) -> Role:
    """A Razorpay field, by its Bronze column's name."""
    return Role(name, (normalise(name),), required)


def _minor(role: str) -> Dsl:
    return Dsl(f'cast(col("{role}"), int)')


def _at(role: str) -> Dsl:
    return Dsl(f'from_unix(col("{role}"))')


def _day(*roles: str) -> Dsl:
    """The day in India of the first of the roles' times that is set."""
    value = (
        f'col("{roles[0]}")' if len(roles) == 1 else f"coalesce({', '.join(f'col("{r}")' for r in roles)})"
    )
    return Dsl(f'local_date(from_unix({value}), "{ZONE}")')


def _status(role: str, pairs: dict[str, str]) -> str:
    written = ", ".join(f'"{k}": "{v}"' for k, v in pairs.items())
    return f'map_values(col("{role}"), {{{written}}}, "other")'


PAYMENT_STATUS = {
    "created": "pending",
    "authorized": "authorised",
    "captured": "captured",
    "refunded": "refunded",
    "failed": "failed",
}
METHODS = {
    "card": "card",
    "netbanking": "netbanking",
    "wallet": "wallet",
    "upi": "upi",
    "emi": "emi",
    "cardless_emi": "emi",
    "bank_transfer": "bank_transfer",
    "emandate": "direct_debit",
    "nach": "direct_debit",
}

PAYMENTS = Template(
    name="razorpay_payments",
    version=1,
    description="Razorpay payments: one row per payment attempt",
    target="payment",
    parser=PARSER,
    stream="payments",
    roles=(
        _role("id", required=True),
        _role("created_at", required=True),
        _role("amount", required=True),
        _role("currency", required=True),
        _role("status"),
        _role("refund_status"),
        _role("method"),
        _role("fee"),
        _role("tax"),
        _role("acquirer_data.rrn"),
    ),
    fields={
        "payment": {
            "code": "id",
            "direction": Dsl('"received"'),
            "paid_at": _at("created_at"),
            "method": Dsl(_status("method", METHODS)),
            "gateway": Dsl('"razorpay"'),
            # A partly refunded payment is "refunded" with refund_status "partial".
            "status": Dsl(
                f'if_(regex_match(col("refund_status"), "^partial$"), "partially_refunded", '
                f"{_status('status', PAYMENT_STATUS)})"
            ),
            "reference": "acquirer_data.rrn",
            "currency": "currency",
            "amount_minor": _minor("amount"),
            "fee_minor": _minor("fee"),
            "tax_on_fee_minor": _minor("tax"),
        },
    },
    key=("id",),
    min_roles=4,
)

ORDERS = Template(
    name="razorpay_orders",
    version=1,
    description="Razorpay orders: one row per order",
    target="order",
    parser=PARSER,
    stream="orders",
    roles=(
        _role("id", required=True),
        _role("created_at", required=True),
        _role("amount", required=True),
        _role("currency"),
        _role("receipt"),
        _role("status"),
    ),
    fields={
        "order": {
            "number": "receipt",
            "ordered_at": _at("created_at"),
            "status": Dsl(_status("status", {"created": "pending", "attempted": "pending", "paid": "paid"})),
            "payment_status": Dsl(
                _status("status", {"created": "pending", "attempted": "pending", "paid": "paid"})
            ),
            "currency": "currency",
            "total_minor": _minor("amount"),
        },
    },
    key=("id",),
    min_roles=3,
)

REFUNDS = Template(
    name="razorpay_refunds",
    version=1,
    description="Razorpay refunds: one row per refund",
    target="refund",
    parser=PARSER,
    stream="refunds",
    roles=(
        _role("id", required=True),
        _role("created_at", required=True),
        _role("amount", required=True),
        _role("currency"),
        _role("status"),
    ),
    fields={
        "refund": {
            "code": "id",
            "refunded_at": _at("created_at"),
            "status": Dsl(
                _status("status", {"pending": "pending", "processed": "processed", "failed": "failed"})
            ),
            "currency": "currency",
            "amount_minor": _minor("amount"),
        },
    },
    key=("id",),
    min_roles=3,
)

SETTLEMENTS = Template(
    name="razorpay_settlements",
    version=1,
    description="Razorpay settlements: one row per payout to the bank",
    target="settlement",
    parser=PARSER,
    stream="settlements",
    roles=(
        _role("id", required=True),
        _role("created_at", required=True),
        _role("amount", required=True),
        _role("status"),
        _role("fees"),
        _role("tax"),
        _role("utr"),
    ),
    fields={
        "settlement": {
            "code": "id",
            "gateway": Dsl('"razorpay"'),
            "settled_on": _day("created_at"),
            "bank_reference": "utr",
            "status": Dsl(
                _status("status", {"created": "pending", "processed": "processed", "failed": "failed"})
            ),
            "currency": Dsl('"INR"'),  # Razorpay settles to an Indian bank account, in rupees
            "net_minor": _minor("amount"),
            "fee_minor": _minor("fees"),
            "tax_minor": _minor("tax"),
        },
    },
    key=("id",),
    min_roles=3,
)

INVOICE_STATUS = {
    "draft": "draft",
    "issued": "issued",
    "partially_paid": "partially_paid",
    "paid": "paid",
    "cancelled": "cancelled",
}

INVOICES = Template(
    name="razorpay_invoices",
    version=1,
    description="Razorpay invoices: one row per invoice (its line items are a child table)",
    target="invoice",
    parser=PARSER,
    stream="invoices",
    roles=(
        _role("id", required=True),
        _role("created_at", required=True),
        _role("date", required=True),
        _role("amount", required=True),
        _role("invoice_number"),
        _role("status"),
        _role("currency"),
        _role("taxable_amount"),
        _role("tax_amount"),
        _role("amount_due"),
        _role("expire_by"),
    ),
    fields={
        "invoice": {
            "number": "invoice_number",
            "issued_on": _day("date", "created_at"),  # a draft has no date yet: the day it was made
            "due_on": _day("expire_by"),
            "status": Dsl(_status("status", INVOICE_STATUS)),
            "currency": "currency",
            "subtotal_minor": _minor("taxable_amount"),
            "tax_minor": _minor("tax_amount"),
            "total_minor": _minor("amount"),
            "balance_due_minor": _minor("amount_due"),
        },
    },
    key=("id",),
    min_roles=4,
)

CUSTOMERS = Template(
    name="razorpay_customers",
    version=1,
    description="Razorpay customers: one row per customer",
    target="party",
    parser=PARSER,
    stream="customers",
    roles=(
        _role("id", required=True),
        _role("name", required=True),
        _role("email"),
        _role("contact"),
        _role("gstin"),
        _role("created_at"),
    ),
    fields={
        "party": {
            "name": "name",
            "code": "id",
            "email": "email",
            "phone_e164": "contact",
            "first_seen_at": _at("created_at"),
        },
        "identifier": {
            "scheme": Dsl('"gstin"'),
            "value": Dsl('gstin_norm(col("gstin"))'),
        },
    },
    key=("id",),
    min_roles=2,
)

SUBSCRIPTION_STATUS = {
    "active": "active",
    "pending": "past_due",  # a charge failed and is being tried again
    "halted": "past_due",  # every retry failed
    "cancelled": "cancelled",
    "completed": "expired",  # every billing cycle charged
    "expired": "expired",
}

SUBSCRIPTIONS = Template(
    name="razorpay_subscriptions",
    version=1,
    description="Razorpay subscriptions: one row per subscription",
    target="subscription",
    parser=PARSER,
    stream="subscriptions",
    roles=(
        _role("id", required=True),
        _role("created_at", required=True),
        _role("status"),
        _role("start_at"),
        _role("current_end"),
        _role("quantity"),
    ),
    fields={
        "subscription": {
            "code": "id",
            "status": Dsl(_status("status", SUBSCRIPTION_STATUS)),
            "started_on": _day("start_at", "created_at"),
            "current_period_end": _day("current_end"),
            "quantity": "quantity",
        },
    },
    key=("id",),
    min_roles=2,
)

TEMPLATES = (PAYMENTS, ORDERS, REFUNDS, SETTLEMENTS, INVOICES, CUSTOMERS, SUBSCRIPTIONS)
STREAMS = frozenset(t.stream for t in TEMPLATES)

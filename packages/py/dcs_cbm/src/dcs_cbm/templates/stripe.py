"""Stripe's streams (P4-T7g, ADR-0135): a template per stream, so a Stripe sync maps with no model (plan D9).

Each is bound to the connector (parser ``stripe``) and to its stream, and reads the columns Bronze writes from Stripe's
objects. What the templates rely on:

* **Amounts** are integers in the currency's smallest unit, already the CBM's minor units; currencies are lower case
  (upper-cased here).
* **Times** are Unix seconds (``from_unix``); a day (an invoice's due date) is the day in UTC.
* **Statuses**: a charge ``succeeded`` (captured, or refunded when ``refunded``), ``pending``, ``failed``; an invoice
  ``draft``, ``open`` (issued), ``paid``, ``uncollectible`` (overdue), ``void``; a refund ``succeeded`` (processed),
  ``pending``, ``failed``, ``canceled``.
* A charge's method is its ``payment_method_details.type``. Links (a charge's customer, a refund's charge) stay in
  ``attributes``: a spec writes references only to the records it creates.

Every stream has a template.
"""

from __future__ import annotations

from dcs_cbm.templates.format import Dsl, Role, Template, normalise

PARSER = "stripe"


def _role(name: str, *, required: bool = False) -> Role:
    """A Stripe field, by its Bronze column's name."""
    return Role(name, (normalise(name),), required)


def _minor(role: str) -> Dsl:
    return Dsl(f'cast(col("{role}"), int)')


def _map(role: str, pairs: dict[str, str], default: str = "other") -> str:
    written = ", ".join(f'"{k}": "{v}"' for k, v in pairs.items())
    return f'map_values(col("{role}"), {{{written}}}, "{default}")'


CURRENCY = Dsl('upper(trim(col("currency")))')
METHODS = {"card": "card", "upi": "upi", "us_bank_account": "bank_transfer", "sepa_debit": "direct_debit",
           "bacs_debit": "direct_debit", "ach_debit": "direct_debit", "link": "wallet", "paypal": "wallet"}  # fmt: skip

CHARGES = Template(
    name="stripe_charges",
    version=1,
    description="Stripe charges: one row per payment taken",
    target="payment",
    parser=PARSER,
    stream="charges",
    roles=(
        _role("id", required=True),
        _role("created", required=True),
        _role("amount", required=True),
        _role("currency", required=True),
        _role("status"),
        _role("refunded"),
        _role("payment_method_details.type"),
        _role("description"),
    ),
    fields={
        "payment": {
            "code": "id",
            "direction": Dsl('"received"'),
            "paid_at": Dsl('from_unix(col("created"))'),
            "method": Dsl(_map("payment_method_details.type", METHODS)),
            "gateway": Dsl('"stripe"'),
            "status": Dsl(
                'if_(regex_match(col("refunded"), "^true$"), "refunded", '
                f"{_map('status', {'succeeded': 'captured', 'pending': 'pending', 'failed': 'failed'})})"
            ),
            "reference": "description",
            "currency": CURRENCY,
            "amount_minor": _minor("amount"),
        },
    },
    key=("id",),
    min_roles=4,
)

CUSTOMERS = Template(
    name="stripe_customers",
    version=1,
    description="Stripe customers: one row per customer",
    target="party",
    parser=PARSER,
    stream="customers",
    roles=(
        _role("id", required=True),
        _role("created", required=True),
        _role("name"),
        _role("email"),
        _role("phone"),
    ),
    fields={
        "party": {
            "name": Dsl('coalesce(col("name"), col("email"), col("id"))'),
            "code": "id",
            "type": Dsl('"b2c"'),
            "email": "email",
            "phone_e164": "phone",
            "first_seen_at": Dsl('from_unix(col("created"))'),
        },
    },
    key=("id",),
    min_roles=2,
)

INVOICES = Template(
    name="stripe_invoices",
    version=1,
    description="Stripe invoices: one row per invoice",
    target="invoice",
    parser=PARSER,
    stream="invoices",
    roles=(
        _role("id", required=True),
        _role("created", required=True),
        _role("total", required=True),
        _role("currency", required=True),
        _role("number"),
        _role("status"),
        _role("due_date"),
        _role("subtotal"),
        _role("amount_remaining"),
    ),
    fields={
        "invoice": {
            "number": Dsl('coalesce(col("number"), col("id"))'),
            "issued_on": Dsl('local_date(from_unix(col("created")), "UTC")'),
            "due_on": Dsl('local_date(from_unix(col("due_date")), "UTC")'),
            "status": Dsl(
                _map(
                    "status",
                    {
                        "draft": "draft",
                        "open": "issued",
                        "paid": "paid",
                        "uncollectible": "overdue",
                        "void": "void",
                    },
                )
            ),
            "currency": CURRENCY,
            "subtotal_minor": _minor("subtotal"),
            "total_minor": _minor("total"),
            "balance_due_minor": _minor("amount_remaining"),
        },
    },
    key=("id",),
    min_roles=4,
)

REFUNDS = Template(
    name="stripe_refunds",
    version=1,
    description="Stripe refunds: one row per refund of a charge",
    target="refund",
    parser=PARSER,
    stream="refunds",
    roles=(
        _role("id", required=True),
        _role("created", required=True),
        _role("amount", required=True),
        _role("currency", required=True),
        _role("status"),
        _role("reason"),
    ),
    fields={
        "refund": {
            "code": "id",
            "refunded_at": Dsl('from_unix(col("created"))'),
            "reason": "reason",
            "status": Dsl(
                _map(
                    "status",
                    {"succeeded": "processed", "pending": "pending", "failed": "failed", "canceled": "other"},
                )
            ),
            "currency": CURRENCY,
            "amount_minor": _minor("amount"),
        },
    },
    key=("id",),
    min_roles=4,
)

TEMPLATES = (CHARGES, CUSTOMERS, INVOICES, REFUNDS)
STREAMS = frozenset(t.stream for t in TEMPLATES)

"""Odoo's streams (P4-T7f, ADR-0134): a template per stream, so an Odoo sync maps with no model (plan D9).

Each is bound to the connector (parser ``odoo``) and to its stream, and reads the columns Bronze writes from the
records the connector keeps: a link as ``<field>.id`` and ``<field>.name``, an empty field as null. What the templates
rely on:

* **Times** are UTC as ``YYYY-MM-DD HH:MM:SS``; dates ``YYYY-MM-DD``.
* **Money**: in the record's ``currency_id.name`` (Odoo's currency code), else the books'.
* **States** are Odoo's: a document ``draft``, ``cancel`` (cancelled), or ``posted`` with its ``payment_state``
  (``not_paid`` issued, ``partial``, ``in_payment`` and ``paid`` paid, ``reversed`` void); a payment ``draft``
  (pending), ``posted`` (captured), ``cancel`` (failed); a sale order ``draft``/``sent`` (pending), ``sale``
  (confirmed), ``done`` (fulfilled), ``cancel`` (cancelled).
* **Kinds**: a partner's ranks say whether it is a customer, a supplier or both (a rank of 0 is none), ``is_company``
  a business or a person; a product's ``type``; a payment's ``payment_type``; a lead's ``type``.

Every stream has a template.
"""

from __future__ import annotations

from dcs_cbm.templates.format import CURRENCY, Dsl, Role, Template, normalise

PARSER = "odoo"
STAMP = "%Y-%m-%d %H:%M:%S"
_CURRENCY = f'coalesce(upper(trim(col("currency_id.name"))), {CURRENCY})'


def _role(name: str, *, required: bool = False) -> Role:
    """An Odoo field, by its Bronze column's name."""
    return Role(name, (normalise(name),), required)


def _true(role: str) -> str:
    return f'regex_match(col("{role}"), "^true$")'


def _zero(role: str) -> str:
    return f'regex_match(col("{role}"), "^0$")'


def _minor(role: str) -> Dsl:
    return Dsl(f'to_minor(cast(col("{role}"), decimal), {_CURRENCY})')


def _map(role: str, pairs: dict[str, str], default: str = "other") -> str:
    written = ", ".join(f'"{k}": "{v}"' for k, v in pairs.items())
    return f'map_values(col("{role}"), {{{written}}}, "{default}")'


PARTNERS = Template(
    name="odoo_partners",
    version=1,
    description="Odoo contacts: one row per partner, archived ones too",
    target="party",
    parser=PARSER,
    stream="partners",
    roles=(
        _role("id", required=True),
        _role("name", required=True),
        _role("is_company"),
        _role("email"),
        _role("phone"),
        _role("customer_rank"),
        _role("supplier_rank"),
        _role("active"),
        _role("create_date"),
    ),
    fields={
        "party": {
            "name": "name",
            "code": "id",
            "type": Dsl(
                f'if_({_zero("supplier_rank")}, if_({_true("is_company")}, "b2b", "b2c"), '
                f'if_({_zero("customer_rank")}, "vendor", "both"))'
            ),
            "lifecycle_stage": Dsl(f'if_({_true("active")}, "active", "inactive")'),
            "email": "email",
            "phone_e164": "phone",
            "first_seen_at": Dsl(f'parse_datetime(col("create_date"), "{STAMP}", "UTC")'),
        },
    },
    key=("id",),
    min_roles=2,
)

DOC_STATUS = (
    'if_(regex_match(col("state"), "^draft$"), "draft", '
    'if_(regex_match(col("state"), "^cancel$"), "cancelled", '
    'map_values(col("payment_state"), {"not_paid": "issued", "partial": "partially_paid", "in_payment": "paid", '
    '"paid": "paid", "reversed": "void"}, "other")))'
)


def _document(stream: str, target: str, what: str) -> Template:
    return Template(
        name=f"odoo_{stream}",
        version=1,
        description=f"Odoo {what}: one row per document",
        target=target,
        parser=PARSER,
        stream=stream,
        roles=(
            _role("id", required=True),
            _role("name", required=True),
            _role("amount_total", required=True),
            _role("state", required=True),
            _role("invoice_date", required=True),  # a column always there, null on a draft
            _role("create_date", required=True),
            _role("payment_state"),
            _role("invoice_date_due"),
            _role("currency_id.name"),
            _role("amount_untaxed"),
            _role("amount_tax"),
            _role("amount_residual"),
        ),
        fields={
            target: {
                "number": "name",
                # A draft has no date yet: the day it was written down.
                "issued_on": Dsl(
                    f'coalesce(parse_date(col("invoice_date"), "%Y-%m-%d"), '
                    f'local_date(parse_datetime(col("create_date"), "{STAMP}", "UTC"), "UTC"))'
                ),
                "due_on": Dsl('parse_date(col("invoice_date_due"), "%Y-%m-%d")'),
                "status": Dsl(DOC_STATUS),
                "currency": Dsl(_CURRENCY),
                "subtotal_minor": _minor("amount_untaxed"),
                "tax_minor": _minor("amount_tax"),
                "total_minor": _minor("amount_total"),
                "balance_due_minor": _minor("amount_residual"),
            },
        },
        key=("id",),
        min_roles=6,
    )


INVOICES = _document("invoices", "invoice", "customer invoices")
BILLS = _document("bills", "bill", "vendor bills")

PAYMENTS = Template(
    name="odoo_payments",
    version=1,
    description="Odoo payments: one row per payment received or sent",
    target="payment",
    parser=PARSER,
    stream="payments",
    roles=(
        _role("id", required=True),
        _role("amount", required=True),
        _role("date", required=True),
        _role("name"),
        _role("payment_type"),
        _role("state"),
        _role("currency_id.name"),
    ),
    fields={
        "payment": {
            "code": Dsl('coalesce(col("name"), col("id"))'),
            "direction": Dsl(_map("payment_type", {"inbound": "received", "outbound": "paid"}, "received")),
            "paid_at": Dsl('parse_datetime(col("date"), "%Y-%m-%d", "UTC")'),
            "status": Dsl(
                _map(
                    "state",
                    {"draft": "pending", "posted": "captured", "paid": "captured", "cancel": "failed"},
                )
            ),
            "currency": Dsl(_CURRENCY),
            "amount_minor": _minor("amount"),
        },
    },
    key=("id",),
    min_roles=3,
)

PRODUCTS = Template(
    name="odoo_products",
    version=1,
    description="Odoo products: one row per product or service, archived ones too",
    target="product",
    parser=PARSER,
    stream="products",
    roles=(
        _role("id", required=True),
        _role("name", required=True),
        _role("default_code"),
        _role("type"),
        _role("list_price"),
        _role("standard_price"),
        _role("categ_id.name"),
        _role("active"),
    ),
    fields={
        "product": {
            "code": Dsl('coalesce(col("default_code"), col("id"))'),
            "name": "name",
            "kind": Dsl(
                _map("type", {"consu": "goods", "product": "goods", "service": "service", "combo": "bundle"})
            ),
            "category": "categ_id.name",
            "currency": Dsl(CURRENCY),
            "price_minor": Dsl(f'to_minor(cast(col("list_price"), decimal), {CURRENCY})'),
            "cost_minor": Dsl(f'to_minor(cast(col("standard_price"), decimal), {CURRENCY})'),
            "is_active": Dsl(_true("active")),
        },
    },
    key=("id",),
    min_roles=2,
)

SALE_ORDERS = Template(
    name="odoo_sale_orders",
    version=1,
    description="Odoo sales orders: one row per quotation or order",
    target="order",
    parser=PARSER,
    stream="sale orders",
    roles=(
        _role("id", required=True),
        _role("name", required=True),
        _role("date_order", required=True),
        _role("amount_total", required=True),
        _role("state"),
        _role("currency_id.name"),
        _role("amount_untaxed"),
        _role("amount_tax"),
    ),
    fields={
        "order": {
            "number": "name",
            "status": Dsl(
                _map(
                    "state",
                    {
                        "draft": "pending",
                        "sent": "pending",
                        "sale": "confirmed",
                        "done": "fulfilled",
                        "cancel": "cancelled",
                    },
                )
            ),
            "ordered_at": Dsl(f'parse_datetime(col("date_order"), "{STAMP}", "UTC")'),
            "currency": Dsl(_CURRENCY),
            "subtotal_minor": _minor("amount_untaxed"),
            "tax_minor": _minor("amount_tax"),
            "total_minor": _minor("amount_total"),
        },
    },
    key=("id",),
    min_roles=3,
)

CRM_LEADS = Template(
    name="odoo_crm_leads",
    version=1,
    description="Odoo CRM: one row per lead or opportunity, archived (lost) ones too",
    target="lead",
    parser=PARSER,
    stream="crm leads",
    roles=(
        _role("id", required=True),
        _role("name", required=True),
        _role("type"),
        _role("contact_name"),
        _role("partner_name"),
        _role("email_from"),
        _role("phone"),
        _role("active"),
    ),
    fields={
        "lead": {
            "code": "id",
            "full_name": Dsl('coalesce(col("contact_name"), col("name"))'),
            "email": "email_from",
            "phone_e164": "phone",
            "company_name": "partner_name",
            "interest": "name",
            "status": Dsl(
                f'if_({_true("active")}, if_(regex_match(col("type"), "^opportunity$"), "qualified", "new"), "lost")'
            ),
        },
    },
    key=("id",),
    min_roles=2,
)

TEMPLATES = (PARTNERS, INVOICES, BILLS, PAYMENTS, PRODUCTS, SALE_ORDERS, CRM_LEADS)
STREAMS = frozenset(t.stream for t in TEMPLATES)

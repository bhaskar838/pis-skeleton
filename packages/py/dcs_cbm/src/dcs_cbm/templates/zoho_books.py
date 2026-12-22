"""Zoho Books' streams (P4-T7f, ADR-0134): a template per stream, so a Zoho Books sync maps with no model (plan D9).

Each is bound to the connector (parser ``zoho_books``) and to its stream, and reads the columns Bronze writes from the
API's JSON. What the templates rely on:

* **Dates** are ``YYYY-MM-DD``.
* **Money**: in the document's ``currency_code``; a payment's in the organisation's base currency (``bcy_amount``),
  which DCS takes to be the books'.
* **Statuses** are Zoho's: an invoice ``draft``, ``sent``/``viewed``/``unpaid`` (issued), ``overdue``,
  ``partially_paid``, ``paid``, ``void``; a bill ``open`` (issued), ``overdue``, ``paid``, ``void``; a credit note
  ``open``, ``closed`` (applied), ``void``.
* **Kinds**: a contact's ``contact_type`` (a vendor, else a business), an item's ``product_type``, an account's
  ``account_type`` mapped to asset, liability, equity, income or expense.

Every stream has a template.
"""

from __future__ import annotations

from dcs_cbm.templates.format import CURRENCY, Dsl, Role, Template, normalise

PARSER = "zoho_books"


def _role(name: str, *, required: bool = False) -> Role:
    """A Zoho Books field, by its Bronze column's name."""
    return Role(name, (normalise(name),), required)


def _day(role: str) -> Dsl:
    return Dsl(f'parse_date(col("{role}"), "%Y-%m-%d")')


def _minor(role: str) -> Dsl:
    return Dsl(f'to_minor(cast(col("{role}"), decimal), upper(trim(col("currency_code"))))')


def _map(role: str, pairs: dict[str, str], default: str = "other") -> str:
    written = ", ".join(f'"{k}": "{v}"' for k, v in pairs.items())
    return f'map_values(col("{role}"), {{{written}}}, "{default}")'


def _document(
    stream: str, target: str, key: str, number: str, statuses: dict[str, str], what: str
) -> Template:
    return Template(
        name=f"zoho_books_{stream}",
        version=1,
        description=f"Zoho Books {what}: one row per document",
        target=target,
        parser=PARSER,
        stream=stream,
        roles=(
            _role(key, required=True),
            _role("date", required=True),
            _role("total", required=True),
            _role("currency_code", required=True),
            _role(number),
            _role("due_date"),
            _role("status"),
            _role("balance"),
        ),
        fields={
            target: {
                "number": Dsl(f'coalesce(col("{number}"), col("{key}"))'),
                "issued_on": _day("date"),
                "due_on": _day("due_date"),
                "status": Dsl(_map("status", statuses)),
                "currency": Dsl('upper(trim(col("currency_code")))'),
                "total_minor": _minor("total"),
                "balance_due_minor": _minor("balance"),
            },
        },
        key=(key,),
        min_roles=4,
    )


INVOICES = _document(
    "invoices",
    "invoice",
    "invoice_id",
    "invoice_number",
    {
        "draft": "draft",
        "sent": "issued",
        "viewed": "issued",
        "unpaid": "issued",
        "overdue": "overdue",
        "partially_paid": "partially_paid",
        "paid": "paid",
        "void": "void",
    },
    "invoices",
)
BILLS = _document(
    "bills",
    "bill",
    "bill_id",
    "bill_number",
    {
        "draft": "draft",
        "open": "issued",
        "overdue": "overdue",
        "partially_paid": "partially_paid",
        "paid": "paid",
        "void": "void",
    },
    "bills",
)

CONTACTS = Template(
    name="zoho_books_contacts",
    version=1,
    description="Zoho Books contacts: one row per customer or vendor",
    target="party",
    parser=PARSER,
    stream="contacts",
    roles=(
        _role("contact_id", required=True),
        _role("contact_name", required=True),
        _role("company_name"),
        _role("contact_type"),
        _role("status"),
    ),
    fields={
        "party": {
            "name": "contact_name",
            "legal_name": "company_name",
            "code": "contact_id",
            "type": Dsl('if_(regex_match(col("contact_type"), "^vendor$"), "vendor", "b2b")'),
            "lifecycle_stage": Dsl(_map("status", {"active": "active", "inactive": "inactive"})),
        },
    },
    key=("contact_id",),
    min_roles=2,
)

PAYMENT_MODE = {"cash": "cash", "check": "cheque", "cheque": "cheque", "bank transfer": "bank_transfer",
                "bank remittance": "bank_transfer", "credit card": "card", "upi": "upi"}  # fmt: skip

CUSTOMER_PAYMENTS = Template(
    name="zoho_books_customer_payments",
    version=1,
    description="Zoho Books customer payments: one row per payment received",
    target="payment",
    parser=PARSER,
    stream="customer payments",
    roles=(
        _role("payment_id", required=True),
        _role("date", required=True),
        _role("bcy_amount", required=True),
        _role("payment_number"),
        _role("payment_mode"),
        _role("reference_number"),
    ),
    fields={
        "payment": {
            "code": Dsl('coalesce(col("payment_number"), col("payment_id"))'),
            "direction": Dsl('"received"'),
            "paid_at": Dsl('parse_datetime(col("date"), "%Y-%m-%d", "UTC")'),
            "method": Dsl(_map("payment_mode", PAYMENT_MODE)),
            "status": Dsl('"captured"'),
            "reference": "reference_number",
            "currency": Dsl(CURRENCY),
            "amount_minor": Dsl(f'to_minor(cast(col("bcy_amount"), decimal), {CURRENCY})'),
        },
    },
    key=("payment_id",),
    min_roles=3,
)

ITEMS = Template(
    name="zoho_books_items",
    version=1,
    description="Zoho Books items: one row per good or service",
    target="product",
    parser=PARSER,
    stream="items",
    roles=(
        _role("item_id", required=True),
        _role("name", required=True),
        _role("sku"),
        _role("rate"),
        _role("unit"),
        _role("product_type"),
        _role("status"),
        _role("tax_percentage"),
    ),
    fields={
        "product": {
            "code": Dsl('coalesce(col("sku"), col("item_id"))'),
            "name": "name",
            "kind": Dsl(
                _map("product_type", {"goods": "goods", "service": "service", "digital_service": "digital"})
            ),
            "unit": "unit",
            "tax_rate": Dsl('cast(col("tax_percentage"), decimal)'),
            "currency": Dsl(CURRENCY),
            "price_minor": Dsl(f'to_minor(cast(col("rate"), decimal), {CURRENCY})'),
            "is_active": Dsl('regex_match(col("status"), "^active$")'),
        },
    },
    key=("item_id",),
    min_roles=2,
)

ACCOUNT_KIND = {
    "cash": "asset", "bank": "asset", "other_current_asset": "asset", "fixed_asset": "asset", "other_asset": "asset",
    "accounts_receivable": "asset", "stock": "asset", "other_current_liability": "liability",
    "credit_card": "liability", "long_term_liability": "liability", "other_liability": "liability",
    "accounts_payable": "liability", "equity": "equity", "income": "income", "other_income": "income",
    "expense": "expense", "cost_of_goods_sold": "expense", "other_expense": "expense",
}  # fmt: skip

CHART_OF_ACCOUNTS = Template(
    name="zoho_books_chart_of_accounts",
    version=1,
    description="Zoho Books chart of accounts: one row per account",
    target="ledger_account",
    parser=PARSER,
    stream="chart of accounts",
    roles=(
        _role("account_id", required=True),
        _role("account_name", required=True),
        _role("account_code"),
        _role("account_type"),
    ),
    fields={
        "ledger_account": {
            "code": Dsl('coalesce(col("account_code"), col("account_id"))'),
            "name": "account_name",
            "kind": Dsl(_map("account_type", ACCOUNT_KIND)),
            "group_name": "account_type",
            "is_bank": Dsl('regex_match(col("account_type"), "^bank$")'),
        },
    },
    key=("account_id",),
    min_roles=2,
)

CREDIT_NOTES = Template(
    name="zoho_books_credit_notes",
    version=1,
    description="Zoho Books credit notes: one row per credit given to a customer",
    target="credit_note",
    parser=PARSER,
    stream="credit notes",
    roles=(
        _role("creditnote_id", required=True),
        _role("date", required=True),
        _role("total", required=True),
        _role("currency_code", required=True),
        _role("creditnote_number"),
        _role("status"),
    ),
    fields={
        "credit_note": {
            "number": Dsl('coalesce(col("creditnote_number"), col("creditnote_id"))'),
            "issued_on": _day("date"),
            "status": Dsl(
                _map("status", {"draft": "draft", "open": "open", "closed": "applied", "void": "void"})
            ),
            "currency": Dsl('upper(trim(col("currency_code")))'),
            "total_minor": _minor("total"),
        },
    },
    key=("creditnote_id",),
    min_roles=4,
)

TEMPLATES = (INVOICES, CONTACTS, CUSTOMER_PAYMENTS, BILLS, ITEMS, CHART_OF_ACCOUNTS, CREDIT_NOTES)
STREAMS = frozenset(t.stream for t in TEMPLATES)

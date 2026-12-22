"""QuickBooks Online's streams (P4-T7e, ADR-0133): a template per stream, so a QuickBooks sync maps with no model
(plan D9).

Each is bound to the connector (parser ``quickbooks_online``) and to its stream, and reads the columns Bronze writes
from the API's JSON: a reference is ``<Ref>.value`` and ``<Ref>.name``, an e-mail ``PrimaryEmailAddr.Address``, a
phone ``PrimaryPhone.FreeFormNumber``. What the templates rely on:

* **Dates** (``TxnDate``, ``DueDate``) are ``YYYY-MM-DD``; ``MetaData.CreateTime`` an instant with an offset.
* **Money**: in the transaction's currency (``CurrencyRef.value``), else the books'. A document whose ``Balance`` is
  zero is paid; another is issued (the DSL does not compare amounts, so a part payment reads as issued).
* **Enumerations**: an item's ``Type`` and an account's ``Classification`` are Intuit's values, mapped to the CBM's.
* A customer, vendor or account that is not ``Active`` is inactive. A customer with a company name is a business.
* Links (a document's customer or vendor, a payment's invoices) stay in ``attributes``: a spec writes references only
  to the records it creates.

No template: the child tables Bronze makes of a transaction's ``Line`` list; the rules and the reviewer map them.
"""

from __future__ import annotations

from dcs_cbm.templates.format import CURRENCY, Dsl, Role, Template, normalise

PARSER = "quickbooks_online"
_CURRENCY = f'coalesce(upper(trim(col("CurrencyRef.value"))), {CURRENCY})'
PAID = 'regex_match(col("Balance"), "^0[.0]*$")'


def _role(name: str, *, required: bool = False) -> Role:
    """A QuickBooks field, by its Bronze column's name."""
    return Role(name, (normalise(name),), required)


def _day(role: str) -> Dsl:
    return Dsl(f'parse_date(col("{role}"), "%Y-%m-%d")')


def _minor(role: str) -> Dsl:
    return Dsl(f'to_minor(cast(col("{role}"), decimal), {_CURRENCY})')


def _map(role: str, pairs: dict[str, str], default: str = "other") -> str:
    written = ", ".join(f'"{k}": "{v}"' for k, v in pairs.items())
    return f'map_values(col("{role}"), {{{written}}}, "{default}")'


def _party(stream: str, kind: str) -> Template:
    vendor = kind == "vendor"
    return Template(
        name=f"quickbooks_online_{stream}",
        version=1,
        description=f"QuickBooks {stream}: one row per {kind}",
        target="party",
        parser=PARSER,
        stream=stream,
        roles=(
            _role("Id", required=True),
            _role("DisplayName", required=True),
            _role("CompanyName"),
            _role("PrimaryEmailAddr.Address"),
            _role("PrimaryPhone.FreeFormNumber"),
            _role("Active"),
            _role("MetaData.CreateTime"),
        ),
        fields={
            "party": {
                "name": "DisplayName",
                "legal_name": "CompanyName",
                "code": "Id",
                "type": Dsl('"vendor"' if vendor else 'if_(is_null(col("CompanyName")), "b2c", "b2b")'),
                "lifecycle_stage": Dsl('if_(regex_match(col("Active"), "^true$"), "active", "inactive")'),
                "email": "PrimaryEmailAddr.Address",
                "phone_e164": "PrimaryPhone.FreeFormNumber",
                "first_seen_at": Dsl('parse_datetime(col("MetaData.CreateTime"), "ISO 8601")'),
            },
        },
        key=("Id",),
        min_roles=2,
    )


CUSTOMERS = _party("customers", "customer")
VENDORS = _party("vendors", "vendor")

INVOICES = Template(
    name="quickbooks_online_invoices",
    version=1,
    description="QuickBooks invoices: one row per sales invoice (its lines are a child table)",
    target="invoice",
    parser=PARSER,
    stream="invoices",
    roles=(
        _role("Id", required=True),
        _role("TxnDate", required=True),
        _role("TotalAmt", required=True),
        _role("DocNumber"),
        _role("DueDate"),
        _role("Balance"),
        _role("CurrencyRef.value"),
    ),
    fields={
        "invoice": {
            "number": Dsl('coalesce(col("DocNumber"), col("Id"))'),
            "issued_on": _day("TxnDate"),
            "due_on": _day("DueDate"),
            "status": Dsl(f'if_({PAID}, "paid", "issued")'),
            "currency": Dsl(_CURRENCY),
            "total_minor": _minor("TotalAmt"),
            "balance_due_minor": _minor("Balance"),
        },
    },
    key=("Id",),
    min_roles=3,
)

BILLS = Template(
    name="quickbooks_online_bills",
    version=1,
    description="QuickBooks bills: one row per vendor's bill (its lines are a child table)",
    target="bill",
    parser=PARSER,
    stream="bills",
    roles=(
        _role("Id", required=True),
        _role("TxnDate", required=True),
        _role("TotalAmt", required=True),
        _role("DocNumber"),
        _role("DueDate"),
        _role("Balance"),
        _role("CurrencyRef.value"),
    ),
    fields={
        "bill": {
            "number": Dsl('coalesce(col("DocNumber"), col("Id"))'),
            "issued_on": _day("TxnDate"),
            "due_on": _day("DueDate"),
            "status": Dsl(f'if_({PAID}, "paid", "issued")'),
            "currency": Dsl(_CURRENCY),
            "total_minor": _minor("TotalAmt"),
            "balance_due_minor": _minor("Balance"),
        },
    },
    key=("Id",),
    min_roles=3,
)

PAYMENTS = Template(
    name="quickbooks_online_payments",
    version=1,
    description="QuickBooks payments: one row per payment received from a customer",
    target="payment",
    parser=PARSER,
    stream="payments",
    roles=(
        _role("Id", required=True),
        _role("TxnDate", required=True),
        _role("TotalAmt", required=True),
        _role("PaymentRefNum"),
        _role("CurrencyRef.value"),
    ),
    fields={
        "payment": {
            "code": "Id",
            "direction": Dsl('"received"'),
            "paid_at": Dsl('parse_datetime(col("TxnDate"), "%Y-%m-%d", "UTC")'),
            "status": Dsl('"captured"'),
            "reference": "PaymentRefNum",
            "currency": Dsl(_CURRENCY),
            "amount_minor": _minor("TotalAmt"),
        },
    },
    key=("Id",),
    min_roles=3,
)

ITEM_KIND = {"Inventory": "goods", "NonInventory": "goods", "Service": "service", "Group": "bundle"}

ITEMS = Template(
    name="quickbooks_online_items",
    version=1,
    description="QuickBooks products and services: one row per item",
    target="product",
    parser=PARSER,
    stream="items",
    roles=(
        _role("Id", required=True),
        _role("Name", required=True),
        _role("Sku"),
        _role("Type"),
        _role("UnitPrice"),
        _role("PurchaseCost"),
        _role("Active"),
    ),
    fields={
        "product": {
            "code": Dsl('coalesce(col("Sku"), col("Id"))'),
            "name": "Name",
            "kind": Dsl(_map("Type", ITEM_KIND)),
            "currency": Dsl(CURRENCY),
            "price_minor": Dsl(f'to_minor(cast(col("UnitPrice"), decimal), {CURRENCY})'),
            "cost_minor": Dsl(f'to_minor(cast(col("PurchaseCost"), decimal), {CURRENCY})'),
            "is_active": Dsl('regex_match(col("Active"), "^true$")'),
        },
    },
    key=("Id",),
    min_roles=2,
)

CLASSIFICATION = {"Asset": "asset", "Liability": "liability", "Equity": "equity", "Revenue": "income",
                  "Expense": "expense"}  # fmt: skip

ACCOUNTS = Template(
    name="quickbooks_online_accounts",
    version=1,
    description="QuickBooks chart of accounts: one row per account",
    target="ledger_account",
    parser=PARSER,
    stream="accounts",
    roles=(
        _role("Id", required=True),
        _role("Name", required=True),
        _role("AcctNum"),
        _role("AccountType"),
        _role("Classification"),
        _role("CurrencyRef.value"),
    ),
    fields={
        "ledger_account": {
            "code": Dsl('coalesce(col("AcctNum"), col("Id"))'),
            "name": "Name",
            "kind": Dsl(_map("Classification", CLASSIFICATION)),
            "group_name": "AccountType",
            "is_bank": Dsl('regex_match(col("AccountType"), "^Bank$")'),
            "currency": Dsl(_CURRENCY),
        },
    },
    key=("Id",),
    min_roles=2,
)

CREDIT_MEMOS = Template(
    name="quickbooks_online_credit_memos",
    version=1,
    description="QuickBooks credit memos: one row per credit given to a customer",
    target="credit_note",
    parser=PARSER,
    stream="credit memos",
    roles=(
        _role("Id", required=True),
        _role("TxnDate", required=True),
        _role("TotalAmt", required=True),
        _role("DocNumber"),
        _role("RemainingCredit"),
        _role("CurrencyRef.value"),
    ),
    fields={
        "credit_note": {
            "number": Dsl('coalesce(col("DocNumber"), col("Id"))'),
            "issued_on": _day("TxnDate"),
            "status": Dsl('if_(regex_match(col("RemainingCredit"), "^0[.0]*$"), "applied", "open")'),
            "currency": Dsl(_CURRENCY),
            "total_minor": _minor("TotalAmt"),
        },
    },
    key=("Id",),
    min_roles=3,
)

TEMPLATES = (CUSTOMERS, VENDORS, INVOICES, BILLS, PAYMENTS, ITEMS, ACCOUNTS, CREDIT_MEMOS)
STREAMS = frozenset(t.stream for t in TEMPLATES)

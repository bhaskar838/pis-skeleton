"""Xero's streams (P4-T7e, ADR-0133): a template per stream, so a Xero sync maps with no model (plan D9).

Each is bound to the connector (parser ``xero``) and to its stream, and reads the columns Bronze writes from Xero's
JSON, whose Microsoft JSON dates the connector writes as ISO 8601 in UTC. What the templates rely on:

* **Dates**: a document's ``Date`` and ``DueDate`` are midnight UTC of their day (``local_date`` in UTC); a record's
  ``UpdatedDateUTC`` an instant.
* **Money**: in the document's ``CurrencyCode``; a payment's in its invoice's.
* **Statuses** are Xero's: a document ``DRAFT`` or ``SUBMITTED`` (awaiting approval) is a draft, ``AUTHORISED`` issued,
  ``PAID`` paid, ``VOIDED`` void, ``DELETED`` cancelled; a payment ``AUTHORISED`` is captured, ``DELETED`` other.
* **Kinds**: a payment's ``PaymentType`` says whether it was received or paid; an account's ``Class`` its kind; a
  contact that is a supplier and not a customer is a vendor, one that is both is both.
* Links (a document's contact, a payment's invoice) stay in ``attributes``: a spec writes references only to the
  records it creates.

No template: the child tables Bronze makes of lists (a document's ``LineItems``, a contact's ``Phones``); the rules and
the reviewer map them.
"""

from __future__ import annotations

from dcs_cbm.templates.format import Dsl, Role, Template, normalise

PARSER = "xero"
DOC_STATUS = {"DRAFT": "draft", "SUBMITTED": "draft", "AUTHORISED": "issued", "PAID": "paid", "VOIDED": "void",
              "DELETED": "cancelled"}  # fmt: skip


def _role(name: str, *, required: bool = False) -> Role:
    """A Xero field, by its Bronze column's name."""
    return Role(name, (normalise(name),), required)


def _day(role: str) -> Dsl:
    return Dsl(f'local_date(parse_datetime(col("{role}"), "ISO 8601"), "UTC")')


def _minor(role: str, currency: str = "CurrencyCode") -> Dsl:
    return Dsl(f'to_minor(cast(col("{role}"), decimal), upper(trim(col("{currency}"))))')


def _map(role: str, pairs: dict[str, str], default: str = "other") -> str:
    written = ", ".join(f'"{k}": "{v}"' for k, v in pairs.items())
    return f'map_values(col("{role}"), {{{written}}}, "{default}")'


def _document(stream: str, target: str, number: str, what: str) -> Template:
    return Template(
        name=f"xero_{stream}",
        version=1,
        description=f"Xero {what}: one row per document (its line items are a child table)",
        target=target,
        parser=PARSER,
        stream=stream,
        roles=(
            _role("InvoiceID", required=True),  # sales invoices and bills are one resource
            _role("Date", required=True),
            _role("Total", required=True),
            _role("CurrencyCode", required=True),
            _role(number),
            _role("DueDate"),
            _role("Status"),
            _role("SubTotal"),
            _role("TotalTax"),
            _role("AmountDue"),
        ),
        fields={
            target: {
                "number": Dsl(f'coalesce(col("{number}"), col("InvoiceID"))'),
                "issued_on": _day("Date"),
                "due_on": _day("DueDate"),
                "status": Dsl(_map("Status", DOC_STATUS)),
                "currency": Dsl('upper(trim(col("CurrencyCode")))'),
                "subtotal_minor": _minor("SubTotal"),
                "tax_minor": _minor("TotalTax"),
                "total_minor": _minor("Total"),
                "balance_due_minor": _minor("AmountDue"),
            },
        },
        key=("InvoiceID",),
        min_roles=4,
    )


INVOICES = _document("invoices", "invoice", "InvoiceNumber", "sales invoices")
BILLS = _document("bills", "bill", "InvoiceNumber", "bills")

CREDIT_STATUS = {
    "DRAFT": "draft",
    "SUBMITTED": "draft",
    "AUTHORISED": "open",
    "PAID": "applied",
    "VOIDED": "void",
}

CREDIT_NOTES = Template(
    name="xero_credit_notes",
    version=1,
    description="Xero sales credit notes: one row per credit note",
    target="credit_note",
    parser=PARSER,
    stream="credit notes",
    roles=(
        _role("CreditNoteID", required=True),
        _role("Date", required=True),
        _role("Total", required=True),
        _role("CurrencyCode", required=True),
        _role("CreditNoteNumber"),
        _role("Status"),
        _role("TotalTax"),
    ),
    fields={
        "credit_note": {
            "number": Dsl('coalesce(col("CreditNoteNumber"), col("CreditNoteID"))'),
            "issued_on": _day("Date"),
            "status": Dsl(_map("Status", CREDIT_STATUS)),
            "currency": Dsl('upper(trim(col("CurrencyCode")))'),
            "tax_minor": _minor("TotalTax"),
            "total_minor": _minor("Total"),
        },
    },
    key=("CreditNoteID",),
    min_roles=4,
)

DIRECTION = {"ACCRECPAYMENT": "received", "ARCREDITPAYMENT": "paid", "ACCPAYPAYMENT": "paid",
             "APCREDITPAYMENT": "received"}  # fmt: skip

PAYMENTS = Template(
    name="xero_payments",
    version=1,
    description="Xero payments: one row per payment received or made against an invoice or bill",
    target="payment",
    parser=PARSER,
    stream="payments",
    roles=(
        _role("PaymentID", required=True),
        _role("Date", required=True),
        _role("Amount", required=True),
        _role("Invoice.CurrencyCode", required=True),
        _role("PaymentType"),
        _role("Status"),
        _role("Reference"),
    ),
    fields={
        "payment": {
            "code": "PaymentID",
            "direction": Dsl(_map("PaymentType", DIRECTION, "received")),
            "paid_at": Dsl('parse_datetime(col("Date"), "ISO 8601")'),
            "status": Dsl('if_(regex_match(col("Status"), "^AUTHORISED$"), "captured", "other")'),
            "reference": "Reference",
            "currency": Dsl('upper(trim(col("Invoice.CurrencyCode")))'),
            "amount_minor": _minor("Amount", "Invoice.CurrencyCode"),
        },
    },
    key=("PaymentID",),
    min_roles=4,
)

CONTACTS = Template(
    name="xero_contacts",
    version=1,
    description="Xero contacts: one row per customer or supplier (their phones are a child table)",
    target="party",
    parser=PARSER,
    stream="contacts",
    roles=(
        _role("ContactID", required=True),
        _role("Name", required=True),
        _role("EmailAddress"),
        _role("IsSupplier"),
        _role("IsCustomer"),
        _role("ContactStatus"),
    ),
    fields={
        "party": {
            "name": "Name",
            "code": "ContactID",
            "type": Dsl(
                'if_(regex_match(col("IsSupplier"), "^true$"), '
                'if_(regex_match(col("IsCustomer"), "^true$"), "both", "vendor"), "b2b")'
            ),
            "lifecycle_stage": Dsl(_map("ContactStatus", {"ACTIVE": "active", "ARCHIVED": "inactive"})),
            "email": "EmailAddress",
        },
    },
    key=("ContactID",),
    min_roles=2,
)

ACCOUNT_KIND = {"ASSET": "asset", "LIABILITY": "liability", "EQUITY": "equity", "REVENUE": "income",
                "EXPENSE": "expense"}  # fmt: skip

ACCOUNTS = Template(
    name="xero_accounts",
    version=1,
    description="Xero chart of accounts: one row per account",
    target="ledger_account",
    parser=PARSER,
    stream="accounts",
    roles=(
        _role("AccountID", required=True),
        _role("Name", required=True),
        _role("Code"),
        _role("Type"),
        _role("Class"),
    ),
    fields={
        "ledger_account": {
            "code": Dsl('coalesce(col("Code"), col("AccountID"))'),
            "name": "Name",
            "kind": Dsl(_map("Class", ACCOUNT_KIND)),
            "group_name": "Type",
            "is_bank": Dsl('regex_match(col("Type"), "^BANK$")'),
        },
    },
    key=("AccountID",),
    min_roles=2,
)

USERS = Template(
    name="xero_users",
    version=1,
    description="Xero users: one row per person with access to the organisation",
    target="employee",
    parser=PARSER,
    stream="users",
    roles=(
        _role("UserID", required=True),
        _role("LastName", required=True),
        _role("FirstName"),
        _role("EmailAddress"),
    ),
    fields={
        "employee": {
            "employee_code": "UserID",
            "full_name": Dsl(
                'trim(concat(coalesce(col("FirstName"), ""), " ", coalesce(col("LastName"), "")))'
            ),
            "email": "EmailAddress",
        },
    },
    key=("UserID",),
    min_roles=2,
)

TEMPLATES = (INVOICES, BILLS, CREDIT_NOTES, PAYMENTS, CONTACTS, ACCOUNTS, USERS)
STREAMS = frozenset(t.stream for t in TEMPLATES)

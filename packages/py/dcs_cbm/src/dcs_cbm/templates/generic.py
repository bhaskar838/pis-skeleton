"""Generic exports any billing or accounting tool writes: an invoice register and a customer list.

**Invoice register**: one row per invoice, keyed by its number, which must be unique (a register that repeats the
number has a row per item, and the rules map those with their lines). It needs the number, the date, the total and
one more role. The customer's name stays in ``attributes``: linking it to a party is entity resolution (P7). A
register of payments (payment or receipt columns) or of items (item, quantity) is refused.

**Customer list**: one row per customer or other party, keyed by its code, else by its name, which must then be
unique. It needs the name, under a header that says what kind of name (customer, client, company, party), and two
more roles. The address goes to an ``address`` and a GSTIN to an ``identifier``, each only when the list has one.
An export of orders, invoices or amounts is refused: it names customers but is not a list of them.
"""

from __future__ import annotations

from dcs_cbm.templates.format import Dsl, Role, Template

INVOICE_REGISTER = Template(
    name="invoice_register",
    version=1,
    description="a register of invoices, one row per invoice",
    target="invoice",
    roles=(
        Role(
            "number",
            (
                "invoice no",
                "invoice number",
                "invoice",
                "invoice id",
                "invoice num",
                "inv no",
                "bill no",
                "bill number",
            ),
            required=True,
        ),
        Role(
            "date",
            ("invoice date", "date", "issue date", "issued on", "date issued", "bill date", "inv date"),
            True,
        ),
        Role(
            "total",
            (
                "total",
                "invoice total",
                "total amount",
                "invoice amount",
                "invoice value",
                "gross",
                "gross amount",
                "grand total",
            ),
            required=True,
        ),
        Role(
            "customer",
            ("customer", "customer name", "client", "client name", "party", "party name", "bill to"),
        ),
        Role("due", ("due date", "due on", "payment due", "payment due date")),
        Role("currency", ("currency", "currency code", "ccy")),
        Role(
            "net",
            (
                "net",
                "net amount",
                "subtotal",
                "sub total",
                "taxable value",
                "taxable amount",
                "amount before tax",
            ),
        ),
        Role("tax", ("tax", "tax amount", "total tax", "vat", "vat amount", "gst", "gst amount")),
        Role("discount", ("discount", "discount amount")),
        Role("balance", ("balance", "balance due", "amount due", "outstanding", "outstanding amount")),
        Role("status", ("status", "invoice status", "payment status")),
        Role("place_of_supply", ("place of supply", "pos")),
    ),
    fields={
        "invoice": {
            "number": "number",
            "issued_on": "date",
            "due_on": "due",
            "status": "status",
            "place_of_supply": "place_of_supply",
            "currency": "currency",
            "subtotal_minor": "net",
            "discount_minor": "discount",
            "tax_minor": "tax",
            "total_minor": "total",
            "balance_due_minor": "balance",
        },
    },
    key=("number",),
    min_roles=4,
    refuses=(
        "payment date",
        "payment mode",
        "payment method",
        "payment id",
        "payment no",
        "receipt no",
        "receipt number",
        "receipt date",
        "transaction id",
        "utr",
        "item",
        "item name",
        "product",
        "product name",
        "quantity",
        "qty",
    ),
)

CUSTOMER_LIST = Template(
    name="customer_list",
    version=1,
    description="a list of customers or other parties, one row per party",
    target="party",
    roles=(
        Role(
            "name",
            (
                "customer",
                "customer name",
                "cust name",
                "client",
                "client name",
                "company",
                "company name",
                "party",
                "party name",
                "business name",
                "organisation",
                "organisation name",
                "organization",
                "organization name",
            ),
            required=True,
        ),
        Role(
            "code",
            (
                "customer id",
                "customer code",
                "customer no",
                "customer number",
                "cust id",
                "cust code",
                "client id",
                "client code",
                "party id",
                "party code",
            ),
        ),
        Role("email", ("email", "e mail", "email id", "email address", "mail id")),
        Role(
            "phone",
            (
                "phone",
                "phone no",
                "phone number",
                "mobile",
                "mobile no",
                "mobile number",
                "contact no",
                "tel",
            ),
        ),
        Role("website", ("website", "web", "url")),
        Role("gstin", ("gstin", "gstin no", "gstin uin", "gst no", "gst number")),
        Role("address", ("address", "full address", "billing address", "postal address")),
        Role("city", ("city", "town")),
        Role("state", ("state", "province")),
        Role(
            "postal_code",
            ("postcode", "post code", "postal code", "pin", "pincode", "pin code", "zip", "zip code"),
        ),
        Role("country", ("country",)),
    ),
    fields={
        "party": {
            "name": "name",
            "code": "code",
            "email": "email",
            "phone_e164": "phone",
            "website": "website",
            "country_code": "country",
        },
        "address": {
            "full_address": "address",
            "city": "city",
            "state": "state",
            "postal_code": "postal_code",
            "country_code": "country",
        },
        "identifier": {
            "scheme": Dsl('"gstin"'),
            "value": Dsl('gstin_norm(col("gstin"))'),
        },
    },
    key=("code", "name"),
    min_roles=3,
    refuses=(
        "order id",
        "order no",
        "order number",
        "order date",
        "order total",
        "invoice no",
        "invoice number",
        "invoice date",
        "quantity",
        "qty",
        "amount",
        "total",
    ),
)

TEMPLATES = (INVOICE_REGISTER, CUSTOMER_LIST)

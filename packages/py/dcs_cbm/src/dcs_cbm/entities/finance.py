"""Finance domain (SPEC §6.3): what the business bills and pays, its books and its bank.

``fx_rate`` waits for a rate source (P2-Q1, plan D12). Bank account numbers are secret identifiers (§8.6): a bank
transaction names the account as the business calls it, never by its number.
"""

from __future__ import annotations

import datetime as dt
import decimal as dec
from typing import Annotated, Literal
from uuid import UUID

from dcs_cbm import model as m
from dcs_cbm.model import CoreEntity, Domain, EntityKind, Pii

DIM, FACT = EntityKind.DIMENSION, EntityKind.FACT
DOC_STATUS = Literal["draft", "issued", "partially_paid", "paid", "overdue", "void", "cancelled", "other"]
METHODS = Literal[
    "cash",
    "card",
    "upi",
    "netbanking",
    "wallet",
    "bank_transfer",
    "cheque",
    "emi",
    "cod",
    "direct_debit",
    "other",
]


@m.entity(
    "ledger_account",
    domain=Domain.FINANCE,
    kind=DIM,
    label="Ledger account",
    description="An account in the chart of accounts: a ledger, with the group it sits under.",
    synonyms=("ledger", "ledgers", "account", "chart of accounts", "gl account", "khata", "ledger master"),
)
class LedgerAccount(CoreEntity):
    code: Annotated[
        str | None, m.text("The account's code.", synonyms=("account code", "ledger code", "gl code"))
    ] = None
    name: Annotated[
        str | None,
        m.text(
            "The account's name.",
            synonyms=("ledger", "ledger name", "account", "account name", "particulars"),
            needed=True,
            required=True,
        ),
    ] = None
    kind: Annotated[
        Literal["asset", "liability", "equity", "income", "expense", "other"] | None,
        m.enum(
            "Asset, liability, equity, income or expense.",
            synonyms=("type", "account type", "nature"),
            needed=True,
        ),
    ] = None
    group_name: Annotated[
        str | None,
        m.text(
            "The group it sits under: Sundry Debtors, Bank Accounts ...",
            synonyms=("group", "under", "parent", "primary group"),
        ),
    ] = None
    parent_account_id: Annotated[UUID | None, m.ref("ledger_account", "The account it sits under.")] = None
    party_id: Annotated[UUID | None, m.ref("party", "The party, for a customer's or vendor's ledger.")] = None
    is_bank: Annotated[bool | None, m.boolean("A bank or cash account.", synonyms=("bank", "is bank"))] = None
    currency: Annotated[str | None, m.currency("The account's currency.", synonyms=("currency",))] = None
    opening_balance_minor: Annotated[
        int | None,
        m.money(
            "Opening balance, debit positive, in minor units.",
            synonyms=("opening balance", "opening", "op bal"),
        ),
    ] = None


@m.entity(
    "invoice",
    domain=Domain.FINANCE,
    kind=FACT,
    label="Invoice",
    description="A sales invoice: who was billed, when, what is due and when.",
    synonyms=("invoice", "invoices", "bill", "sales invoice", "tax invoice", "sales register", "receivable"),
)
class Invoice(CoreEntity):
    number: Annotated[
        str | None,
        m.text(
            "The invoice's number.",
            synonyms=("invoice no", "invoice number", "bill no", "inv no", "voucher no", "invoice id"),
            needed=True,
            semantic="invoice_no",
        ),
    ] = None
    party_id: Annotated[
        UUID | None,
        m.ref("party", "The customer billed.", synonyms=("customer", "party", "billed to"), needed=True),
    ] = None
    order_id: Annotated[UUID | None, m.ref("order", "The order it bills.")] = None
    issued_on: Annotated[
        dt.date | None,
        m.date(
            "The invoice date.",
            synonyms=("invoice date", "date", "bill date", "issued on"),
            needed=True,
            required=True,
        ),
    ] = None
    due_on: Annotated[
        dt.date | None, m.date("When payment is due.", synonyms=("due date", "payment due"), needed=True)
    ] = None
    status: Annotated[
        DOC_STATUS | None,
        m.enum("Where the invoice stands.", synonyms=("status", "payment status"), needed=True),
    ] = None
    place_of_supply: Annotated[
        str | None,
        m.text("GST place of supply (state).", synonyms=("place of supply", "pos", "supply state")),
    ] = None
    currency: Annotated[str | None, m.currency("Currency of the amounts.", synonyms=("currency",))] = None
    subtotal_minor: Annotated[
        int | None,
        m.money("Total before tax, in minor units.", synonyms=("subtotal", "taxable value", "sub total")),
    ] = None
    discount_minor: Annotated[int | None, m.money("Discount, in minor units.", synonyms=("discount",))] = None
    tax_minor: Annotated[
        int | None, m.money("Tax, in minor units.", synonyms=("tax", "gst", "total tax", "vat"))
    ] = None
    total_minor: Annotated[
        int | None,
        m.money(
            "Grand total, in minor units.",
            synonyms=("total", "invoice total", "amount", "invoice value", "grand total"),
            needed=True,
        ),
    ] = None
    balance_due_minor: Annotated[
        int | None,
        m.money(
            "Still unpaid, in minor units.",
            synonyms=("balance", "balance due", "outstanding", "due"),
            needed=True,
        ),
    ] = None


@m.entity(
    "invoice_line",
    domain=Domain.FINANCE,
    kind=FACT,
    label="Invoice line",
    description="One line of an invoice.",
    synonyms=("invoice line", "invoice item", "line item"),
)
class InvoiceLine(CoreEntity):
    invoice_id: Annotated[UUID | None, m.ref("invoice", "The invoice.", needed=True, required=True)] = None
    line_no: Annotated[int | None, m.integer("The line's number.", synonyms=("line", "sr no", "s no"))] = None
    product_id: Annotated[UUID | None, m.ref("product", "The product or service.")] = None
    description: Annotated[
        str | None,
        m.text("The line's text.", synonyms=("description", "item", "particulars", "product"), needed=True),
    ] = None
    hsn_code: Annotated[str | None, m.text("HSN or SAC code.", synonyms=("hsn", "sac", "hsn/sac"))] = None
    quantity: Annotated[
        dec.Decimal | None, m.decimal("Quantity.", precision=18, scale=4, synonyms=("quantity", "qty"))
    ] = None
    unit: Annotated[str | None, m.text("Unit.", synonyms=("unit", "uom"))] = None
    tax_rate: Annotated[
        dec.Decimal | None,
        m.decimal(
            "Tax rate as a fraction.", precision=6, scale=4, synonyms=("gst rate", "tax rate", "rate %")
        ),
    ] = None
    currency: Annotated[str | None, m.currency("Currency of the amounts.", synonyms=("currency",))] = None
    unit_price_minor: Annotated[
        int | None, m.money("Price per unit, in minor units.", synonyms=("rate", "price", "unit price"))
    ] = None
    discount_minor: Annotated[int | None, m.money("Discount, in minor units.", synonyms=("discount",))] = None
    taxable_minor: Annotated[
        int | None, m.money("Taxable value, in minor units.", synonyms=("taxable value", "taxable"))
    ] = None
    tax_minor: Annotated[int | None, m.money("Tax, in minor units.", synonyms=("tax", "gst"))] = None
    total_minor: Annotated[
        int | None,
        m.money("The line's total, in minor units.", synonyms=("amount", "total", "line total"), needed=True),
    ] = None


@m.entity(
    "credit_note",
    domain=Domain.FINANCE,
    kind=FACT,
    label="Credit note",
    description="A credit note: an amount given back against an invoice, for a return, a discount or a mistake.",
    synonyms=("credit note", "credit notes", "cn", "sales return"),
)
class CreditNote(CoreEntity):
    number: Annotated[
        str | None,
        m.text(
            "Its number.", synonyms=("credit note no", "cn no", "number"), needed=True, semantic="invoice_no"
        ),
    ] = None
    party_id: Annotated[UUID | None, m.ref("party", "The customer.", needed=True)] = None
    invoice_id: Annotated[UUID | None, m.ref("invoice", "The invoice it credits.")] = None
    issued_on: Annotated[
        dt.date | None, m.date("Its date.", synonyms=("date", "credit note date"), needed=True)
    ] = None
    reason: Annotated[str | None, m.text("Why.", synonyms=("reason", "remarks"))] = None
    status: Annotated[
        Literal["draft", "open", "applied", "refunded", "void", "other"] | None,
        m.enum("Where it stands.", synonyms=("status",)),
    ] = None
    currency: Annotated[str | None, m.currency("Currency of the amounts.", synonyms=("currency",))] = None
    tax_minor: Annotated[int | None, m.money("Tax, in minor units.", synonyms=("tax", "gst"))] = None
    total_minor: Annotated[
        int | None,
        m.money("The total, in minor units.", synonyms=("total", "amount", "credit amount"), needed=True),
    ] = None


@m.entity(
    "settlement",
    domain=Domain.FINANCE,
    kind=FACT,
    label="Settlement",
    description="A payout from a payment gateway or marketplace to the bank: what was collected, kept and paid out.",
    synonyms=("settlement", "settlements", "payout", "payouts", "remittance", "disbursement"),
)
class Settlement(CoreEntity):
    code: Annotated[
        str | None, m.text("The settlement's ID.", synonyms=("settlement id", "payout id"), needed=True)
    ] = None
    gateway: Annotated[
        str | None,
        m.text(
            "Who paid out: Razorpay, Stripe, Amazon ...",
            synonyms=("gateway", "provider", "marketplace"),
            needed=True,
        ),
    ] = None
    settled_on: Annotated[
        dt.date | None,
        m.date("When it reached the bank.", synonyms=("settled on", "settlement date", "date"), needed=True),
    ] = None
    bank_reference: Annotated[
        str | None, m.text("The bank's reference.", synonyms=("utr", "bank reference", "reference"))
    ] = None
    status: Annotated[
        Literal["pending", "processed", "failed", "other"] | None,
        m.enum("Where it stands.", synonyms=("status",)),
    ] = None
    currency: Annotated[str | None, m.currency("Currency of the amounts.", synonyms=("currency",))] = None
    gross_minor: Annotated[
        int | None, m.money("Collected, in minor units.", synonyms=("gross", "amount", "collected"))
    ] = None
    fee_minor: Annotated[
        int | None, m.money("Fees kept, in minor units.", synonyms=("fee", "fees", "commission"))
    ] = None
    tax_minor: Annotated[
        int | None, m.money("Tax on the fees, in minor units.", synonyms=("tax", "gst on fee"))
    ] = None
    adjustments_minor: Annotated[
        int | None,
        m.money(
            "Refunds, chargebacks and other adjustments, in minor units.", synonyms=("adjustments", "refunds")
        ),
    ] = None
    net_minor: Annotated[
        int | None,
        m.money(
            "Paid out, in minor units.", synonyms=("net", "settled amount", "payout amount"), needed=True
        ),
    ] = None


@m.entity(
    "payment",
    domain=Domain.FINANCE,
    kind=FACT,
    label="Payment",
    description="Money received from a customer or paid to a vendor: how, through which gateway, for what.",
    synonyms=("payment", "payments", "receipt", "collection", "transaction", "jama"),
)
class Payment(CoreEntity):
    code: Annotated[
        str | None,
        m.text(
            "The payment's ID or receipt number.",
            synonyms=("payment id", "receipt no", "transaction id", "txn id"),
        ),
    ] = None
    direction: Annotated[
        Literal["received", "paid"] | None,
        m.enum("Received from a customer, or paid to a vendor.", synonyms=("type", "direction")),
    ] = None
    party_id: Annotated[UUID | None, m.ref("party", "Who paid, or was paid.", needed=True)] = None
    invoice_id: Annotated[
        UUID | None, m.ref("invoice", "The invoice it pays.", synonyms=("invoice", "against"))
    ] = None
    order_id: Annotated[UUID | None, m.ref("order", "The order it pays.", synonyms=("order id", "order"))] = (
        None
    )
    paid_at: Annotated[
        dt.datetime | None,
        m.timestamp(
            "When.",
            synonyms=("payment date", "date", "created at", "received on"),
            needed=True,
            required=True,
        ),
    ] = None
    method: Annotated[
        METHODS | None,
        m.enum(
            "How it was paid.", synonyms=("method", "payment method", "mode", "payment mode"), needed=True
        ),
    ] = None
    gateway: Annotated[
        str | None,
        m.text(
            "The gateway or processor.",
            synonyms=("gateway", "processor", "provider", "acquirer"),
            needed=True,
        ),
    ] = None
    status: Annotated[
        Literal[
            "pending",
            "authorised",
            "captured",
            "failed",
            "refunded",
            "partially_refunded",
            "disputed",
            "other",
        ]
        | None,
        m.enum("Where it stands.", synonyms=("status", "payment status"), needed=True),
    ] = None
    reference: Annotated[
        str | None,
        m.text("Bank or cheque reference.", synonyms=("utr", "rrn", "cheque no", "reference", "ref no")),
    ] = None
    settlement_id: Annotated[UUID | None, m.ref("settlement", "The payout it was settled in.")] = None
    currency: Annotated[str | None, m.currency("Currency of the amounts.", synonyms=("currency",))] = None
    amount_minor: Annotated[
        int | None,
        m.money("The amount, in minor units.", synonyms=("amount", "amount paid", "received"), needed=True),
    ] = None
    fee_minor: Annotated[
        int | None, m.money("Gateway fee, in minor units.", synonyms=("fee", "fees", "mdr"), needed=True)
    ] = None
    tax_on_fee_minor: Annotated[
        int | None, m.money("Tax on the fee, in minor units.", synonyms=("tax", "gst on fee"))
    ] = None


@m.entity(
    "refund",
    domain=Domain.FINANCE,
    kind=FACT,
    label="Refund",
    description="Money given back to a customer.",
    synonyms=("refund", "refunds", "chargeback", "reversal"),
)
class Refund(CoreEntity):
    code: Annotated[str | None, m.text("The refund's ID.", synonyms=("refund id",))] = None
    payment_id: Annotated[UUID | None, m.ref("payment", "The payment refunded.", needed=True)] = None
    order_id: Annotated[UUID | None, m.ref("order", "The order.")] = None
    party_id: Annotated[UUID | None, m.ref("party", "The customer.")] = None
    refunded_at: Annotated[
        dt.datetime | None, m.timestamp("When.", synonyms=("refund date", "date", "created at"), needed=True)
    ] = None
    reason: Annotated[str | None, m.text("Why.", synonyms=("reason", "notes"), pii=Pii.PII)] = None
    status: Annotated[
        Literal["pending", "processed", "failed", "other"] | None,
        m.enum("Where it stands.", synonyms=("status",)),
    ] = None
    currency: Annotated[str | None, m.currency("Currency of the amount.", synonyms=("currency",))] = None
    amount_minor: Annotated[
        int | None, m.money("The amount, in minor units.", synonyms=("amount", "refund amount"), needed=True)
    ] = None


@m.entity(
    "bill",
    domain=Domain.FINANCE,
    kind=FACT,
    label="Bill",
    description="A vendor's bill to the business (payables): what is owed, to whom, by when.",
    synonyms=("bill", "bills", "purchase invoice", "vendor bill", "purchase register", "payable"),
)
class Bill(CoreEntity):
    number: Annotated[
        str | None,
        m.text(
            "The vendor's bill number.",
            synonyms=("bill no", "invoice no", "supplier invoice no"),
            needed=True,
            semantic="invoice_no",
        ),
    ] = None
    party_id: Annotated[
        UUID | None, m.ref("party", "The vendor.", synonyms=("vendor", "supplier"), needed=True)
    ] = None
    issued_on: Annotated[
        dt.date | None,
        m.date("The bill date.", synonyms=("bill date", "invoice date", "date"), needed=True, required=True),
    ] = None
    due_on: Annotated[dt.date | None, m.date("When it is due.", synonyms=("due date",))] = None
    status: Annotated[DOC_STATUS | None, m.enum("Where it stands.", synonyms=("status",), needed=True)] = None
    currency: Annotated[str | None, m.currency("Currency of the amounts.", synonyms=("currency",))] = None
    subtotal_minor: Annotated[
        int | None, m.money("Total before tax, in minor units.", synonyms=("subtotal", "taxable value"))
    ] = None
    tax_minor: Annotated[int | None, m.money("Tax, in minor units.", synonyms=("tax", "gst", "itc"))] = None
    total_minor: Annotated[
        int | None,
        m.money("The total, in minor units.", synonyms=("total", "amount", "bill amount"), needed=True),
    ] = None
    balance_due_minor: Annotated[
        int | None, m.money("Still unpaid, in minor units.", synonyms=("balance", "outstanding", "due"))
    ] = None


@m.entity(
    "bill_line",
    domain=Domain.FINANCE,
    kind=FACT,
    label="Bill line",
    description="One line of a vendor's bill.",
    synonyms=("bill line", "bill item", "purchase line"),
)
class BillLine(CoreEntity):
    bill_id: Annotated[UUID | None, m.ref("bill", "The bill.", needed=True, required=True)] = None
    line_no: Annotated[int | None, m.integer("The line's number.", synonyms=("line", "sr no"))] = None
    product_id: Annotated[UUID | None, m.ref("product", "The product bought.")] = None
    ledger_account_id: Annotated[UUID | None, m.ref("ledger_account", "The expense or stock account.")] = None
    description: Annotated[
        str | None, m.text("The line's text.", synonyms=("description", "item", "particulars"))
    ] = None
    quantity: Annotated[
        dec.Decimal | None, m.decimal("Quantity.", precision=18, scale=4, synonyms=("quantity", "qty"))
    ] = None
    currency: Annotated[str | None, m.currency("Currency of the amounts.", synonyms=("currency",))] = None
    unit_price_minor: Annotated[
        int | None, m.money("Price per unit, in minor units.", synonyms=("rate", "price"))
    ] = None
    tax_minor: Annotated[int | None, m.money("Tax, in minor units.", synonyms=("tax", "gst"))] = None
    total_minor: Annotated[
        int | None, m.money("The line's total, in minor units.", synonyms=("amount", "total"), needed=True)
    ] = None


@m.entity(
    "expense",
    domain=Domain.FINANCE,
    kind=FACT,
    label="Expense",
    description="Money spent: a staff claim, a card spend, a petty-cash entry.",
    synonyms=("expense", "expenses", "claim", "reimbursement", "petty cash", "kharcha", "spend"),
)
class Expense(CoreEntity):
    incurred_on: Annotated[
        dt.date | None,
        m.date(
            "When it was spent.", synonyms=("date", "expense date", "spent on"), needed=True, required=True
        ),
    ] = None
    category: Annotated[
        str | None,
        m.text(
            "What kind: travel, meals, software ...",
            synonyms=("category", "expense type", "head"),
            needed=True,
        ),
    ] = None
    description: Annotated[
        str | None,
        m.text("What it was for.", synonyms=("description", "purpose", "details", "narration"), pii=Pii.PII),
    ] = None
    employee_id: Annotated[
        UUID | None, m.ref("employee", "Who spent it.", synonyms=("claimant", "employee", "spent by"))
    ] = None
    party_id: Annotated[
        UUID | None, m.ref("party", "The vendor.", synonyms=("vendor", "merchant", "paid to"))
    ] = None
    ledger_account_id: Annotated[UUID | None, m.ref("ledger_account", "The expense account.")] = None
    method: Annotated[
        METHODS | None, m.enum("How it was paid.", synonyms=("payment method", "paid by", "mode"))
    ] = None
    reimbursable: Annotated[
        bool | None, m.boolean("The business owes it back to the employee.", synonyms=("reimbursable",))
    ] = None
    status: Annotated[
        Literal["submitted", "approved", "reimbursed", "rejected", "paid", "other"] | None,
        m.enum("Where it stands.", synonyms=("status", "claim status")),
    ] = None
    exchange_rate: Annotated[
        dec.Decimal | None,
        m.decimal(
            "The rate the source used to convert the amount, as written there.",
            precision=18,
            scale=8,
            synonyms=("exchange rate", "fx rate", "rate", "conversion rate"),
        ),
    ] = None
    currency: Annotated[str | None, m.currency("Currency it was spent in.", synonyms=("currency",))] = None
    amount_minor: Annotated[
        int | None, m.money("The amount, in minor units.", synonyms=("amount", "total", "cost"), needed=True)
    ] = None
    tax_minor: Annotated[
        int | None, m.money("Tax included, in minor units.", synonyms=("tax", "gst", "vat"))
    ] = None


@m.entity(
    "journal_entry",
    domain=Domain.FINANCE,
    kind=FACT,
    label="Journal entry",
    description="A voucher in the books: a sales, purchase, receipt, payment, contra or journal entry.",
    synonyms=("journal", "voucher", "vouchers", "day book", "daybook", "journal entry", "entry"),
)
class JournalEntry(CoreEntity):
    number: Annotated[
        str | None, m.text("The voucher number.", synonyms=("voucher no", "vch no", "entry no", "jv no"))
    ] = None
    voucher_type: Annotated[
        str | None,
        m.text(
            "The voucher type: Sales, Purchase, Receipt, Payment ...",
            synonyms=("voucher type", "vch type", "vch_type", "type"),
            needed=True,
        ),
    ] = None
    entry_date: Annotated[
        dt.date | None,
        m.date(
            "The voucher date.", synonyms=("date", "voucher date", "entry date"), needed=True, required=True
        ),
    ] = None
    narration: Annotated[
        str | None,
        m.text("The voucher's narration.", synonyms=("narration", "remarks", "description"), pii=Pii.PII),
    ] = None
    party_id: Annotated[
        UUID | None, m.ref("party", "The party it concerns.", synonyms=("party", "party name"))
    ] = None
    reference: Annotated[
        str | None,
        m.text("A reference: bill or cheque number.", synonyms=("reference", "ref no", "bill ref")),
    ] = None
    currency: Annotated[str | None, m.currency("Currency of the amount.", synonyms=("currency",))] = None
    amount_minor: Annotated[
        int | None,
        m.money(
            "The voucher's amount (its debits), in minor units.", synonyms=("amount", "total"), needed=True
        ),
    ] = None


@m.entity(
    "journal_line",
    domain=Domain.FINANCE,
    kind=FACT,
    label="Journal line",
    description="One ledger line of a voucher: the account and its debit or credit.",
    synonyms=("journal line", "ledger entry", "ledger entries", "posting", "ledger statement"),
)
class JournalLine(CoreEntity):
    journal_entry_id: Annotated[UUID | None, m.ref("journal_entry", "The voucher.", needed=True)] = None
    ledger_account_id: Annotated[
        UUID | None,
        m.ref("ledger_account", "The account.", synonyms=("ledger", "account", "particulars"), needed=True),
    ] = None
    party_id: Annotated[UUID | None, m.ref("party", "The party, for a party's ledger.")] = None
    line_no: Annotated[int | None, m.integer("The line's number.", synonyms=("line", "sr no"))] = None
    entry_date: Annotated[
        dt.date | None, m.date("The date.", synonyms=("date", "posting date"), needed=True)
    ] = None
    narration: Annotated[
        str | None,
        m.text("The line's narration.", synonyms=("narration", "particulars", "remarks"), pii=Pii.PII),
    ] = None
    currency: Annotated[str | None, m.currency("Currency of the amounts.", synonyms=("currency",))] = None
    debit_minor: Annotated[
        int | None, m.money("Debit, in minor units.", synonyms=("debit", "dr", "debit amount"), needed=True)
    ] = None
    credit_minor: Annotated[
        int | None,
        m.money("Credit, in minor units.", synonyms=("credit", "cr", "credit amount"), needed=True),
    ] = None
    balance_minor: Annotated[
        int | None,
        m.money(
            "Running balance after the line, debit positive, in minor units.",
            synonyms=("balance", "closing balance"),
        ),
    ] = None


@m.entity(
    "tax_line",
    domain=Domain.FINANCE,
    kind=FACT,
    label="Tax line",
    description="One tax on an invoice, bill or credit note: GST (CGST, SGST, IGST), cess, VAT, TDS.",
    synonyms=("tax", "gst", "tax breakup", "tax summary", "cgst", "sgst", "igst", "vat"),
)
class TaxLine(CoreEntity):
    invoice_id: Annotated[UUID | None, m.ref("invoice", "The invoice.")] = None
    invoice_line_id: Annotated[UUID | None, m.ref("invoice_line", "The invoice line.")] = None
    bill_id: Annotated[UUID | None, m.ref("bill", "The bill.")] = None
    credit_note_id: Annotated[UUID | None, m.ref("credit_note", "The credit note.")] = None
    tax_type: Annotated[
        Literal["cgst", "sgst", "igst", "utgst", "cess", "vat", "sales_tax", "tds", "tcs", "other"] | None,
        m.enum("Which tax.", synonyms=("tax type", "tax", "tax head"), needed=True, required=True),
    ] = None
    rate: Annotated[
        dec.Decimal | None,
        m.decimal("Rate as a fraction.", precision=6, scale=4, synonyms=("rate", "tax rate", "gst %")),
    ] = None
    jurisdiction: Annotated[
        str | None, m.text("State or country taxed.", synonyms=("state", "place of supply", "jurisdiction"))
    ] = None
    currency: Annotated[str | None, m.currency("Currency of the amounts.", synonyms=("currency",))] = None
    taxable_minor: Annotated[
        int | None, m.money("Taxable value, in minor units.", synonyms=("taxable value", "taxable amount"))
    ] = None
    amount_minor: Annotated[
        int | None, m.money("Tax, in minor units.", synonyms=("amount", "tax amount"), needed=True)
    ] = None


@m.entity(
    "bank_transaction",
    domain=Domain.FINANCE,
    kind=FACT,
    label="Bank transaction",
    description="A line of a bank statement.",
    synonyms=("bank statement", "bank transaction", "statement", "passbook", "bank book"),
)
class BankTransaction(CoreEntity):
    ledger_account_id: Annotated[UUID | None, m.ref("ledger_account", "The bank account in the books.")] = (
        None
    )
    account_name: Annotated[
        str | None,
        m.text(
            "The account as the business calls it (never its number).",
            synonyms=("account", "bank", "account name"),
        ),
    ] = None
    posted_on: Annotated[
        dt.date | None,
        m.date(
            "Posting date.",
            synonyms=("date", "txn date", "transaction date", "posting date"),
            needed=True,
            required=True,
        ),
    ] = None
    value_date: Annotated[dt.date | None, m.date("Value date.", synonyms=("value date", "value dt"))] = None
    description: Annotated[
        str | None,
        m.text(
            "The bank's description.",
            synonyms=("description", "narration", "particulars", "details", "memo"),
            pii=Pii.PII,
            needed=True,
        ),
    ] = None
    reference: Annotated[
        str | None, m.text("Cheque or reference number.", synonyms=("chq no", "ref no", "reference", "utr"))
    ] = None
    direction: Annotated[
        Literal["credit", "debit"] | None,
        m.enum("Money in (credit) or out (debit).", synonyms=("cr/dr", "type", "dr/cr"), needed=True),
    ] = None
    counterparty: Annotated[
        str | None,
        m.text(
            "Who paid or was paid, as the bank wrote it.",
            synonyms=("payee", "beneficiary", "counterparty"),
            pii=Pii.PII,
        ),
    ] = None
    party_id: Annotated[UUID | None, m.ref("party", "The party, once matched.")] = None
    payment_id: Annotated[UUID | None, m.ref("payment", "The payment, once matched.")] = None
    category: Annotated[str | None, m.text("The business's category.", synonyms=("category", "head"))] = None
    currency: Annotated[str | None, m.currency("Currency of the amounts.", synonyms=("currency",))] = None
    amount_minor: Annotated[
        int | None,
        m.money(
            "The amount, always positive, in minor units.",
            synonyms=("amount", "withdrawal", "deposit"),
            needed=True,
        ),
    ] = None
    balance_minor: Annotated[
        int | None, m.money("Balance after it, in minor units.", synonyms=("balance", "closing balance"))
    ] = None


@m.entity(
    "cost_centre",
    domain=Domain.FINANCE,
    kind=DIM,
    label="Cost centre",
    description=(
        "What the books split income and costs by beside the ledgers: a branch, a project, a vehicle. "
        "An employee is never one here, though a payroll may keep people as cost centres."
    ),
    synonyms=("cost centre", "cost centres", "cost center", "profit centre", "cost centre master"),
)
class CostCentre(CoreEntity):
    code: Annotated[
        str | None,
        m.text("The cost centre's code.", synonyms=("cost centre code", "cost center code", "cc code")),
    ] = None
    name: Annotated[
        str | None,
        m.text(
            "The cost centre's name.",
            synonyms=("cost centre", "cost centre name", "cost center", "cost center name"),
            needed=True,
            required=True,
        ),
    ] = None
    parent_name: Annotated[
        str | None,
        m.text("The cost centre it sits under, by name.", synonyms=("parent", "under", "parent cost centre")),
    ] = None
    parent_cost_centre_id: Annotated[
        UUID | None, m.ref("cost_centre", "The cost centre it sits under, once linked.")
    ] = None
    category: Annotated[
        str | None,
        m.text(
            "What it is one of: branches, projects ... (Tally's cost category).",
            synonyms=("category", "cost category", "cost centre category"),
            needed=True,
        ),
    ] = None

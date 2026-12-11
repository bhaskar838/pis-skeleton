"""Tally's day book (ADR-0026's ``tally/1`` streams): vouchers and their ledger entries.

**Vouchers** become journal entries, keyed by Tally's GUID. Tally writes dates as ``YYYYMMDD``. A voucher that is
not in the books is left out: one the export marks deleted (``ACTION="Delete"``), cancelled or optional (a
memorandum). The party's ledger name stays in ``attributes``: linking it to a party is entity resolution (P7).

**Ledger entries** become journal lines. Tally writes a debit as a negative amount with ``ISDEEMEDPOSITIVE`` Yes,
and a credit as a positive amount with No: the line's debit or credit is the amount without its sign, and the other
side is 0 (version 2, P2-T16: version 1 left it empty, which the dry run counts as an amount that did not parse,
so every line was quarantined; ADR-0081). The voucher
and the ledger are references to other streams' records, which a spec cannot write (P7). Nothing in a line tells it
apart from another line of its voucher, so the rules key it by a hash of its values, and a person checks it.

A voucher's type (Sales, Receipt ...) stays its ``voucher_type``: whether sales vouchers should also become invoices
and receipts payments is P2-Q9.
"""

from __future__ import annotations

from dcs_cbm.templates.format import CURRENCY, Dsl, Role, Template

YES = r'"(?i)^\\s*yes\\s*$"'  # a Tally logical, in the DSL's regex subset


def _yes(role: str) -> Dsl:
    return Dsl(f'regex_match(col("{role}"), {YES})')


VOUCHERS = Template(
    name="tally_vouchers",
    version=1,
    description="Tally day book: vouchers",
    target="journal_entry",
    parser="tally",
    stream="vouchers",
    roles=(
        Role("guid", ("guid",), required=True),
        Role("date", ("date",), required=True),
        Role("voucher_type", ("vouchertypename",), required=True),
        Role("number", ("vouchernumber",)),
        Role("narration", ("narration",)),
        Role("reference", ("reference",)),
        Role("action", ("action",)),
        Role("cancelled", ("iscancelled",)),
        Role("optional", ("isoptional",)),
        Role("deleted", ("isdeleted",)),
    ),
    fields={
        "journal_entry": {
            "number": "number",
            "voucher_type": "voucher_type",
            "entry_date": Dsl('parse_date(col("date"), "%Y%m%d")'),
            "narration": "narration",
            "reference": "reference",
        },
    },
    key=("guid",),
    row_filters=(
        Dsl(r'regex_match(col("action"), "(?i)^\\s*delete\\s*$")'),
        _yes("cancelled"),
        _yes("optional"),
        _yes("deleted"),
    ),
)

_UNSIGNED = r'parse_amount(regex_replace(col("amount"), "^\\s*-", ""), "en_IN")'
_ZERO = "cast(lit(0), decimal)"

LEDGER_ENTRIES = Template(
    name="tally_ledger_entries",
    version=2,
    description="Tally day book: the vouchers' ledger entries",
    target="journal_line",
    parser="tally",
    stream="vouchers ledger entries",
    roles=(
        Role("voucher", ("parent row",), required=True),
        Role("ledger", ("ledgername",), required=True),
        Role("positive", ("isdeemedpositive",), required=True),
        Role("amount", ("amount",), required=True),
    ),
    fields={
        "journal_line": {
            "debit_minor": Dsl(f"to_minor(if_({_yes('positive').text}, {_UNSIGNED}, {_ZERO}), {CURRENCY})"),
            "credit_minor": Dsl(f"to_minor(if_({_yes('positive').text}, {_ZERO}, {_UNSIGNED}), {CURRENCY})"),
            "currency": Dsl(CURRENCY),
        },
    },
)

TEMPLATES = (VOUCHERS, LEDGER_ENTRIES)

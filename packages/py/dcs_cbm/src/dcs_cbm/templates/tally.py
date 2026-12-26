"""Tally: the day book (ADR-0026's ``tally/1`` streams) and the masters (ADR-0163).

**Vouchers** become journal entries, keyed by Tally's GUID. Tally writes dates as ``YYYYMMDD``. A voucher that is
not in the books is left out: one the export marks deleted (``ACTION="Delete"``), cancelled or optional (a
memorandum). The party's ledger name stays in ``attributes``: linking it to a party is entity resolution (P7).

**Ledger entries** become journal lines. The amount's sign says the side: Tally writes a debit as a negative amount
and a credit as a positive one. ``ISDEEMEDPOSITIVE`` only says on which side of the voucher the line was typed: a
discount typed on the credit side of a sale is a negative amount there, and a debit (version 3; versions 1 and 2 went
by the flag). The line's debit or credit is the amount without its sign, and the other side is 0. An amount in
another currency ends in what it is in the books' (``-$ 500.00 @ 82.50/$ = -41250.00``), which is the one read. The
voucher and the ledger are references to other streams' records, which no template writes yet (P5-Q18). A line read over
the Bridge has a key of its own; in a file nothing tells it apart from another line of its voucher, so the rules key
it by a hash of its values, and a person checks it.

**Ledgers** become ledger accounts. What kind of account one is follows from which of Tally's own 28 groups it sits
under: over the Bridge the nearest one, however many groups of the business's own are between (``_group``); in a file
only the group it hangs from, and a ledger under one of the business's own groups has no kind. The opening balance is
debit positive in the CBM and debit negative in Tally. A ledger under Sundry Debtors or Sundry Creditors is also a
party: a business customer or a vendor, with its address and GSTIN.

**Stock items** become products, and the inventory items the business counts them as. **Godowns** become locations.

**Cost centres** become cost centres, with the name of the one each sits under and their cost category. Tally's
payroll keeps every employee as a cost centre too (``FORPAYROLL``), with their PAN and bank account, and employee
groups the same way. The parser gives them tables of their own, and this template leaves out any it still meets
(ADR-0165).

A voucher's type (Sales, Receipt ...) stays its ``voucher_type``: whether sales vouchers should also become invoices
and receipts payments is P2-Q9.

A read of a company brings more than this: groups, units, employees, voucher types, bill and cost centre allocations.
``kept`` says which of its streams are kept in Bronze as they came, without asking the model or a person about them.
"""

from __future__ import annotations

from collections.abc import Iterable

from dcs_cbm.templates.format import CURRENCY, Dsl, Role, Template, Value, normalise

PARSER = "tally"
YES = r'"(?i)^\\s*yes\\s*$"'  # a Tally logical, in the DSL's regex subset


def _yes(role: str) -> Dsl:
    return Dsl(f'regex_match(col("{role}"), {YES})')


VOUCHERS = Template(
    name="tally_vouchers",
    version=1,
    description="Tally day book: vouchers",
    target="journal_entry",
    parser=PARSER,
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


def _said(role: str) -> Dsl:
    """A name chosen from a list. Tally writes "none" as the control character U+0004 and a word: `` Primary`` at the
    top of a tree, `` Not Applicable`` elsewhere."""
    return Dsl(
        rf'if_(regex_match(col("{role}"), "(?i)^[^a-z0-9]*(primary|not applicable)\\s*$"), null, trim(col("{role}")))'
    )


def _booked(role: str) -> str:
    """An amount in the books' currency: what follows the ``=`` of one in another, else all of it."""
    return f'split_part(col("{role}"), "=", -1)'


def _debit(role: str) -> str:
    return rf'regex_match({_booked(role)}, "^\\s*-")'


def _unsigned(role: str) -> str:
    return rf'regex_replace({_booked(role)}, "^\\s*-", "")'


_LINE = f'parse_amount({_unsigned("amount")}, "en_IN")'
_ZERO = "cast(lit(0), decimal)"

LEDGER_ENTRIES = Template(
    name="tally_ledger_entries",
    version=3,
    description="Tally day book: the vouchers' ledger entries",
    target="journal_line",
    parser=PARSER,
    stream="vouchers ledger entries",
    roles=(
        Role("voucher", ("parent row",), required=True),
        Role("ledger", ("ledgername",), required=True),
        Role("amount", ("amount",), required=True),
    ),
    fields={
        "journal_line": {
            "debit_minor": Dsl(f"to_minor(if_({_debit('amount')}, {_LINE}, {_ZERO}), {CURRENCY})"),
            "credit_minor": Dsl(f"to_minor(if_({_debit('amount')}, {_ZERO}, {_LINE}), {CURRENCY})"),
            "currency": Dsl(CURRENCY),
        },
    },
)

# Tally's own groups, by what they hold. The others (Branch / Divisions, Suspense A/c) say nothing about a ledger.
_GROUPS = {
    "asset": (
        "Bank Accounts",
        "Cash-in-Hand",
        "Current Assets",
        "Deposits (Asset)",
        "Fixed Assets",
        "Investments",
        "Loans & Advances (Asset)",
        "Misc. Expenses (ASSET)",
        "Stock-in-Hand",
        "Sundry Debtors",
    ),
    "liability": (
        "Bank OD A/c",
        "Current Liabilities",
        "Duties & Taxes",
        "Loans (Liability)",
        "Provisions",
        "Secured Loans",
        "Sundry Creditors",
        "Unsecured Loans",
    ),
    "equity": ("Capital Account", "Reserves & Surplus"),
    "income": ("Direct Incomes", "Indirect Incomes", "Sales Accounts"),
    "expense": ("Direct Expenses", "Indirect Expenses", "Purchase Accounts"),
    "other": ("Branch / Divisions", "Suspense A/c"),
}


def _by_group(role: str, values: Iterable[tuple[str, str]]) -> Dsl:
    pairs = ", ".join(f'"{group}": "{value}"' for group, value in values)
    return Dsl(f'map_values(col("{role}"), {{{pairs}}}, null)')


def _ledgers(
    name: str, description: str, group: str, roles: tuple[Role, ...], more: dict[str, Value]
) -> Template:
    """``group``: the role that says which of Tally's groups the ledger is under."""
    debtor = rf'regex_match(col("{group}"), "(?i)^\\s*sundry (debtors|creditors)\\s*$")'
    negated = f'if_({_debit("opening")}, {_unsigned("opening")}, concat("-", trim({_booked("opening")})))'
    return Template(
        name=name,
        version=1,
        description=description,
        target="ledger_account",
        parser=PARSER,
        stream="ledgers",
        roles=(
            Role("name", ("name",), required=True),
            Role("parent", ("parent",), required=True),
            *roles,
            Role("guid", ("guid",)),
            Role("opening", ("openingbalance",)),
            Role("mailing_name", ("mailingname",)),
            Role("email", ("email",)),
            Role("phone", ("ledgermobile", "ledgerphone")),
            Role("website", ("website",)),
            Role("address", ("address",)),
            Role("state", ("ledstatename", "statename")),
            Role("postal_code", ("pincode",)),
            Role("gstin", ("partygstin", "gstin")),
        ),
        fields={
            "ledger_account": {
                "name": "name",
                "kind": _by_group(group, [(g, kind) for kind, groups in _GROUPS.items() for g in groups]),
                "group_name": _said("parent"),
                "currency": Dsl(CURRENCY),
                "opening_balance_minor": Dsl(f'to_minor(parse_amount({negated}, "en_IN"), {CURRENCY})'),
                **more,
            },
            "party": {
                "name": "name",
                "legal_name": "mailing_name",
                "type": _by_group(group, [("Sundry Debtors", "b2b"), ("Sundry Creditors", "vendor")]),
                "email": "email",
                "phone_e164": "phone",
                "website": "website",
            },
            "address": {
                "full_address": "address",
                "state": _said("state"),
                "postal_code": "postal_code",
            },
            "identifier": {
                "scheme": Dsl('"gstin"'),
                "value": Dsl('gstin_norm(col("gstin"))'),
            },
        },
        when={child: Dsl(debtor) for child in ("party", "address", "identifier")},
        key=("key", "guid", "name") if group == "group" else ("guid", "name"),
    )


LEDGERS = _ledgers(
    "tally_ledgers",
    "Tally masters: a company's ledgers, read over the Bridge",
    "group",
    (Role("key", ("key",), required=True), Role("group", ("group",), required=True)),
    {
        "is_bank": Dsl(r'regex_match(col("group"), "(?i)^(bank accounts|bank od a/c|cash-in-hand)$")'),
    },
)
LEDGER_LIST = _ledgers("tally_ledger_list", "Tally masters: an exported list of ledgers", "parent", (), {})

STOCK_ITEMS = Template(
    name="tally_stock_items",
    version=1,
    description="Tally masters: stock items",
    target="product",
    parser=PARSER,
    stream="stock items",
    roles=(
        Role("name", ("name",), required=True),
        Role("key", ("key",)),
        Role("guid", ("guid",)),
        Role("parent", ("parent",)),
        Role("unit", ("baseunits",)),
        Role("hsn", ("hsncode",)),
    ),
    fields={
        "product": {
            "name": "name",
            "kind": Dsl('lit("goods")'),
            "category": _said("parent"),
            "unit": _said("unit"),
            "hsn_code": "hsn",
        },
        "inventory_item": {
            "name": "name",
            "category": _said("parent"),
            "unit": _said("unit"),
        },
    },
    when={"inventory_item": None},
    key=("key", "guid", "name"),
)

GODOWNS = Template(
    name="tally_godowns",
    version=1,
    description="Tally masters: godowns",
    target="location",
    parser=PARSER,
    stream="godowns",
    roles=(
        Role("name", ("name",), required=True),
        Role("key", ("key",)),
        Role("guid", ("guid",)),
    ),
    fields={"location": {"name": "name", "kind": Dsl('lit("warehouse")')}},
    key=("key", "guid", "name"),
)

COST_CENTRES = Template(
    name="tally_cost_centres",
    version=1,
    description="Tally masters: cost centres, employees left out",
    target="cost_centre",
    parser=PARSER,
    stream="cost centres",
    roles=(
        Role("name", ("name",), required=True),
        Role("key", ("key",)),
        Role("guid", ("guid",)),
        Role("parent", ("parent",)),
        Role("category", ("category",)),
        Role("payroll", ("forpayroll",)),
        Role("employee_group", ("isemployeegroup",)),
    ),
    fields={
        "cost_centre": {
            "name": "name",
            "parent_name": _said("parent"),
            "category": _said("category"),
        },
    },
    key=("key", "guid", "name"),
    row_filters=(_yes("payroll"), _yes("employee_group")),
)

TEMPLATES = (VOUCHERS, LEDGER_ENTRIES, LEDGERS, LEDGER_LIST, STOCK_ITEMS, GODOWNS, COST_CENTRES)
_MAPPED = frozenset(t.stream for t in TEMPLATES)


def kept(parser: str | None, stream: str, *, keyed: bool) -> bool:
    """Whether a stream is one a read of a Tally company brings along that no template is for: Tally says what it is
    (groups, units, an allocation), so there is nothing to guess and nothing to ask. ``keyed``: the read gave its
    rows a key, which a file's streams have not."""
    return parser == PARSER and keyed and normalise(stream) not in _MAPPED

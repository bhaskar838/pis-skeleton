"""PayPal's stream (P4-T7g, ADR-0135): its transactions map with no model (plan D9).

Bound to the connector (parser ``paypal``) and the ``transactions`` stream, the template reads the columns Bronze
writes from transaction search's records: ``transaction_info.*`` and ``payer_info.*``. What it relies on:

* **Amounts** are decimal text with a sign: money in is positive, money out (a payment sent, a refund given)
  negative; the CBM keeps the size and says the direction. A fee is negative too.
* **Times** are RFC 3339 with an offset (``parse_datetime``).
* **Status**: ``S`` succeeded (captured), ``P`` pending, ``D`` denied (failed), ``V`` reversed (refunded).
* The event code (``T0006``, a checkout payment) and the payer stay in ``attributes``.
"""

from __future__ import annotations

from dcs_cbm.templates.format import Dsl, Role, Template, normalise

PARSER = "paypal"
INFO = "transaction_info"
_CURRENCY = f'upper(trim(col("{INFO}.transaction_amount.currency_code")))'


def _role(name: str, *, required: bool = False) -> Role:
    """A PayPal field, by its Bronze column's name."""
    return Role(name, (normalise(name),), required)


def _size(role: str) -> Dsl:
    """An amount's size in minor units, its sign dropped (the direction says it)."""
    return Dsl(f'to_minor(cast(regex_replace(col("{role}"), "^-", ""), decimal), {_CURRENCY})')


TRANSACTIONS = Template(
    name="paypal_transactions",
    version=1,
    description="PayPal transactions: one row per payment received or sent, refund or reversal",
    target="payment",
    parser=PARSER,
    stream="transactions",
    roles=(
        _role(f"{INFO}.transaction_id", required=True),
        _role(f"{INFO}.transaction_initiation_date", required=True),
        _role(f"{INFO}.transaction_amount.value", required=True),
        _role(f"{INFO}.transaction_amount.currency_code", required=True),
        _role(f"{INFO}.transaction_status"),
        _role(f"{INFO}.fee_amount.value"),
        _role(f"{INFO}.invoice_id"),
    ),
    fields={
        "payment": {
            "code": f"{INFO}.transaction_id",
            "direction": Dsl(
                f'if_(regex_match(col("{INFO}.transaction_amount.value"), "^-"), "paid", "received")'
            ),
            "paid_at": Dsl(f'parse_datetime(col("{INFO}.transaction_initiation_date"), "ISO 8601")'),
            "method": Dsl('"wallet"'),
            "gateway": Dsl('"paypal"'),
            "status": Dsl(
                f'map_values(col("{INFO}.transaction_status"), '
                '{"S": "captured", "P": "pending", "D": "failed", "V": "refunded"}, "other")'
            ),
            "reference": f"{INFO}.invoice_id",
            "currency": Dsl(_CURRENCY),
            "amount_minor": _size(f"{INFO}.transaction_amount.value"),
            "fee_minor": _size(f"{INFO}.fee_amount.value"),
        },
    },
    key=(f"{INFO}.transaction_id",),
    min_roles=4,
)

TEMPLATES = (TRANSACTIONS,)
STREAMS = frozenset(t.stream for t in TEMPLATES)

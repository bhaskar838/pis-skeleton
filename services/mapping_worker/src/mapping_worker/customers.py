"""Members are customers (P3-T4c, Phase 3 question 2): a row that creates a person and the membership the person
holds also creates a party, the customer the business sells the membership to.

The party is a consumer (``type`` ``b2c``), first seen on the membership's start: the proposal's own expression for
the start with each ``parse_date(x, format)`` read as ``parse_datetime(x, format, zone)`` and each ``cast(x, date)``
as ``parse_datetime(x, "%Y-%m-%d", zone)``, midnight in the organisation's time zone, as the rules read a date column
into a timestamp. A start read any other way (a spreadsheet's day number) leaves ``first_seen_at`` out, and
``ref.customer_count`` falls back to when the source created the row. It is named as the person is when the proposal
reads the person's name. The person and the membership name it (``person.party_id``,
``membership.party_id``), unless the proposal already links them elsewhere. Each row creates its own party, keyed like
the person: entity resolution (P7) merges the rows that are one customer. A member whose customer is another table's
record (a link, ADR-0193) has one already, and the membership is sold to that one too.

``spec.choose`` applies it to the rules' proposal and the model's before either is decided, so whichever wins, the
toolkit's customer tools (``ref.customer_count``) see a member as a customer. The model's prompt is not changed, and
no note is added: notes say what was left out or doubted, and the party is neither (the spec shows it).
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import replace
from typing import Final

from dcs_cbm.model import EntityDef
from dcs_dsl import Call, DslError, DslType, Expr, Literal, Name, check, parse, unparse
from mapping_worker.links import linked
from mapping_worker.proposal import FieldProposal, Proposal, call, ref

MEMBER: Final = "person"
HELD: Final = "membership"
CUSTOMER: Final = "party"
MAX_CHILDREN: Final = 10  # Mapping Spec: also_creates
ISO_DAY: Final = "%Y-%m-%d"  # how cast(x, date) reads text (dcs_dsl.formats.ISO_DATE)


def _as_timestamps(node: Expr, zone: str | None) -> Expr:
    if not isinstance(node, Call):
        return node
    args = tuple(_as_timestamps(a, zone) for a in node.args)
    if node.name == "parse_date" and len(args) == 2:
        return Call("parse_datetime", (*args, Literal(zone)) if zone else args)
    if node.name == "cast" and len(args) == 2 and isinstance(args[1], Name) and args[1].name == "date":
        return _as_timestamps(Call("parse_date", (args[0], Literal(ISO_DAY))), zone)
    return Call(node.name, args)


def first_seen(start: str, columns: Collection[str], zone: str | None) -> str | None:
    """``first_seen_at`` from the membership's ``start_date`` expression: its day at midnight in ``zone`` (UTC when
    the organisation's country keeps several), or None when it cannot be read that way."""
    try:
        when = _as_timestamps(parse(start), zone)
        check(
            when, dict.fromkeys(columns, DslType.TEXT), DslType.TIMESTAMP
        )  # the compiler's view: text columns
    except DslError:
        return None
    return unparse(when)


def customers(
    proposal: Proposal | None, entities: Mapping[str, EntityDef], columns: Collection[str], zone: str | None
) -> Proposal | None:
    """``proposal`` with a party per member row, when it creates a person and a membership and no party yet;
    ``columns`` are the dataset's."""
    if (
        proposal is None
        or proposal.target != MEMBER
        or HELD not in proposal.children
        or CUSTOMER in proposal.fields
        or len(proposal.children) >= MAX_CHILDREN
        or not {MEMBER, HELD, CUSTOMER} <= entities.keys()
    ):
        return proposal
    person, membership = proposal.fields[MEMBER], proposal.fields.get(HELD, {})
    known = person.get("party_id")
    if known is not None and linked(known.expr):
        held = {**membership, "party_id": membership.get("party_id", known)}
        return replace(proposal, fields={**proposal.fields, HELD: held})
    party = {"type": FieldProposal(unparse(call("lit", "b2c")), 1.0)}
    start = membership.get("start_date")
    when = first_seen(start.expr, columns, zone) if start is not None else None
    if start is not None and when is not None:
        party["first_seen_at"] = FieldProposal(when, start.confidence)
    if (name := person.get("full_name")) is not None:
        party["name"] = name
    link = FieldProposal(unparse(ref(CUSTOMER)), 1.0)
    fields = {
        **proposal.fields,
        MEMBER: {**person, "party_id": person.get("party_id", link)},
        HELD: {**membership, "party_id": membership.get("party_id", link)},
        CUSTOMER: party,
    }
    return replace(proposal, children=(*proposal.children, CUSTOMER), fields=fields)

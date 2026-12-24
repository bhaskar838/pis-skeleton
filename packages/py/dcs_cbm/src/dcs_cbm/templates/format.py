"""Mapping templates (P2-T10, ADR-0067): known exports, mapped in advance.

A template names the columns of an export it knows, its *roles*, by the headers that export writes, and says which
CBM field each role fills. When a profiled dataset has a column for every required role, the mapping worker writes
the Mapping Spec from the template instead of guessing (no classifier, no model) with the provenance
``template:<name>@<version>``.

- **Headers** are compared after ``normalise``: words split where a lower-case letter meets a capital, case folded,
  every run of other characters than letters, marks and digits one space (``Invoice No.``, ``invoice_no`` and
  ``InvoiceNo`` are ``invoice no``; Tally's ``@action`` is ``action``). A role's headers are written normalised. A
  header matches exactly, never as a part: ``Due Date`` is not ``date``.
- **Refused headers** keep a generic template off exports it would misread: a register of payments that names the
  invoice each one settles, or an order export with its customer's details.
- **A field's value** is a role or a ``Dsl`` expression. A role is read as the rule draft reads a column it matched
  (the column's profiled format, the organisation's locale, the books' currency); a ``Dsl`` expression is written by
  the template, over ``col("<role>")``, with ``$currency`` for the books' currency. A field whose roles the dataset
  lacks is left out.
- **The source key** is the first of ``key``'s roles whose column the profile found unique. A template with key
  roles does not match a dataset where none is unique: a register keyed by its invoice number that repeats the
  number has one row per item, and the rules map those better. Without key roles, the rules choose the key.
- **Which template**: one bound to a parser (``tally``) and a stream before a generic one, then the one that found
  the most roles.
- **Children**: the worker makes a child when the dataset has a column that only the child reads. ``when`` names the
  children a record makes by what it is (P5-T7b, ADR-0163): a Tally ledger under Sundry Debtors is a customer,
  whatever else the export says about it. Such a child is made for the rows its condition holds for (every row
  without one), and refers to those made before it.

Released templates never change: a new mapping is a new version, so a spec's provenance always says what wrote it.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field

CURRENCY = (
    "$currency"  # in a Dsl expression: the books' currency (the dataset's currency column, else the org's)
)


_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")


def normalise(header: str) -> str:
    """``Invoice No.`` and ``InvoiceNo`` -> ``invoice no``: words split where a lower-case letter or a digit meets a
    capital, case folded, every run of other characters than letters, marks and digits one space, none at either
    end. Marks are kept for scripts that write vowels with them (``ग्राहक``)."""
    split = _CAMEL.sub(" ", header).casefold()
    return " ".join("".join(c if unicodedata.category(c)[0] in "LMN" else " " for c in split).split())


@dataclass(frozen=True)
class Role:
    name: str  # what the template's expressions read: col("<name>")
    headers: tuple[str, ...]  # the headers that fill it, normalised
    required: bool = False


@dataclass(frozen=True)
class Dsl:
    """A Transform DSL expression over the template's roles (``col("<role>")``), and ``$currency``."""

    text: str


Value = str | Dsl  # a role, read as the rules read a matched column, or an expression


@dataclass(frozen=True)
class Template:
    name: str
    version: int
    description: str  # what the template knows, for the reviewer's note
    target: str
    roles: tuple[Role, ...]
    fields: Mapping[str, Mapping[str, Value]]  # entity -> field -> value; the target first, then its children
    key: tuple[str, ...] = ()  # roles that may be the source key, in order; empty: the rules choose
    parser: str | None = None  # the parser family the stream comes from (``tally``); None: any
    stream: str | None = None  # the stream's name, normalised; None: any
    min_roles: int = 1  # roles a dataset must have, the required ones included
    refuses: tuple[str, ...] = ()  # normalised headers that rule the template out
    row_filters: tuple[Dsl, ...] = field(default=())  # rows to leave out, when the roles they read are there
    when: Mapping[str, Dsl | None] = field(
        default_factory=dict
    )  # child -> the rows that make it (None: every row)

    @property
    def id(self) -> str:
        return f"{self.name}@{self.version}"

    @property
    def children(self) -> tuple[str, ...]:
        return tuple(entity for entity in self.fields if entity != self.target)

    def role(self, name: str) -> Role:
        return next(r for r in self.roles if r.name == name)


@dataclass(frozen=True)
class Found:
    template: Template
    columns: Mapping[str, str]  # role -> the dataset's column (its Bronze name)
    key: str | None  # the role that is the source key; None: the rules choose


def match(
    templates: Iterable[Template],
    columns: Sequence[Sequence[str]],
    *,
    parser: str | None,
    stream: str,
    unique: Callable[[str], bool],
) -> Found | None:
    """The template for a dataset, or None. ``columns`` holds each column's headers, its Bronze name first (then the
    header the file had, when Bronze renamed it); ``parser`` is the parser family; ``unique`` says whether the
    profile found a column (by its Bronze name) filled and unique."""
    found = [f for t in templates if (f := _match(t, columns, parser, normalise(stream), unique)) is not None]
    if not found:
        return None
    return max(found, key=lambda f: (f.template.parser is not None, len(f.columns)))


def _match(
    template: Template,
    columns: Sequence[Sequence[str]],
    parser: str | None,
    stream: str,
    unique: Callable[[str], bool],
) -> Found | None:
    if template.parser is not None and template.parser != parser:
        return None
    if template.stream is not None and template.stream != stream:
        return None
    headers = [(names[0], {normalise(n) for n in names}) for names in columns if names]
    if any(normalised & set(template.refuses) for _, normalised in headers):
        return None
    claimed: dict[str, str] = {}
    for role in template.roles:
        wanted = set(role.headers)
        for column, normalised in headers:
            if column not in claimed.values() and normalised & wanted:
                claimed[role.name] = column
                break
    if any(r.required and r.name not in claimed for r in template.roles) or len(claimed) < template.min_roles:
        return None
    key = next((r for r in template.key if r in claimed and unique(claimed[r])), None)
    if template.key and key is None:
        return None
    return Found(template, claimed, key)

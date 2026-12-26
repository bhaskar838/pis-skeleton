"""The rule draft (proposer ``rules:names@1``): the classification's matches written as Transform DSL.

Each matched column becomes the plainest expression of its field's type:

| Field | Expression |
|---|---|
| text | ``trim(col)``; ``email_norm(col)`` for e-mail; ``phone_e164(col, "<country>")`` for phones |
| enum | ``lower(trim(col))`` |
| country, currency | ``upper(trim(col))`` |
| yes/no, whole number | ``cast(col, bool)``, ``cast(col, int)`` |
| decimal | ``parse_amount(col, "<locale>")``: the organisation's, unless the profile read every value with the other |
| | decimal mark (``decimal_comma``, ``decimal_point``) |
| money | ``to_minor(parse_amount(col, "<locale>"), <currency>)``, and the entity's ``currency`` field is set: the |
| | dataset's currency column, else the books' currency; no rule without either |
| date | ``parse_date(col, "<the profiled format>")``; an unpivot's month header gets its day first: |
| | ``parse_date(concat("1 ", trim(col("Date"))), "%d %b-%y")`` (``padded``, P2-T6b2); a date-and-time column in |
| | ISO 8601 as the day in the country's zone: ``local_date(parse_datetime(col, "ISO 8601", "<zone>"), "<zone>")`` |
| timestamp | ``parse_datetime(col, "<the profiled format>", "<the country's zone>")``; a date column is read as |
| | midnight. A country with several zones gets no zone (UTC), and the field at most ``NO_ZONE`` (P2-T6b1); so does |
| | a date taken from such a column |

A child's reference to the target is ``ref(<target>)``. A child with a required field no column fills is not created
(P2-T6b1): its columns stay in ``attributes``, a note says so, and the target still loads.

**Parents** (P2-T14): a text column no field reads that names one of the target's references, by the reference's
name and synonyms (``order.party_id``: customer; ``ticket.assignee_employee_id``: assignee) or as the classifier
matched the referenced entity's name field, becomes that entity's name (``PARENTS``: a party, an employee, a location,
a campaign, a ledger account), and the reference is ``ref(<parent>)``. Each source row creates its own parent row,
keyed like the target's: entity resolution (P7) merges the ones that are one customer.

**Links** (ADR-0193): where the source declares a foreign key to a table whose mapping is known, the reference is that
table's record, ``ref_of(order, "orders", trim(col("order_id")))``, and no parent is made of the row (``links``).

The source key is a key-like column (its name ends in id, code, no, number or key) that the profile found filled and
unique; failing that, a hash of every column, which keeps rows apart but cannot follow a row whose values change, so
it is never sure enough to accept on its own.
Columns no field reads stay in ``attributes`` (the compiler keeps them, ADR-0046). A match Mapping Memory made
(P2-T8c) gets a note saying so, for the reviewer.

**Wide period columns** (P2-T6b2, ``wide``): the draft of an unpivoted dataset carries its unpivot. Its source
key is the row's key (found among the other columns, as above) and the period: ``concat(<row key>, "|",
trim(col("Date")))``, as each source row gives one row per period. A note names the columns.

**Subtotal rows** (P2-T6b1): a text column whose most frequent values (the profile's) include a cell that is only a
total's label (``Total``, ``Sub-total``, ``Grand Total:``) gets a row filter that leaves out the rows it labels:
``regex_match(col, TOTAL_LABEL)``. A total label repeated per group shows among the most frequent values; a single
grand total may not, and the dry run's totals check finds that one (ADR-0062). The filter holds the pattern only,
never a cell value.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import replace

from dcs_cbm.model import MAPPABLE_COMMON, CbmField, EntityDef, FieldType
from dcs_dsl import Expr, Literal, Name, unparse
from dcs_dsl.formats import AMOUNT_LOCALES, ISO_DATETIME_NAME
from mapping_worker import links, names
from mapping_worker.classify import (
    MIN_SCORE,
    PARENTS,
    Classification,
    Match,
    date_format,
    datetime_format,
)
from mapping_worker.facts import AMOUNT_FORMATS, Column, Dataset, Locale
from mapping_worker.proposal import FieldProposal, Proposal, call, col, columns_read, ref

PROPOSER = "rules:names@1"
KEY_WORDS = frozenset({"id", "code", "no", "number", "num", "key"})
UNIQUE_KEY, REPEATED_KEY, HASHED_KEY = 1.0, 0.8, 0.8
CURRENCY = "currency"
# parse_amount's locales differ only in the decimal mark (ADR-0043): one of each.
POINT_LOCALE, COMMA_LOCALE = "en_US", "de_DE"
NO_ZONE = 0.6  # a timestamp read as UTC because the organisation's country has several time zones
UTC = "UTC"
# A cell that is only a total's label, in the DSL's regex subset (ADR-0064), and as Python reads the profile's values.
TOTAL_LABEL = r"(?i)^\s*(grand\s*total|sub\s*-?\s*total|total)\s*:?\s*$"
TOTAL_TEXT = re.compile(TOTAL_LABEL.removeprefix("(?i)"), re.IGNORECASE)
MAX_FILTERS = 20  # Mapping Spec: row_filters
MAX_CHILDREN = 10  # Mapping Spec: also_creates


def remembered(orgs: int) -> str:
    """Where a match from Mapping Memory came from, without naming anyone."""
    if orgs == 0:
        return "matched from Mapping Memory: accepted before in this organisation"
    return f"matched from Mapping Memory: accepted by {orgs} other organisations"


def amount_locale(column: Column, locale: Locale) -> str:
    """The organisation's amount locale, unless the profile read every value with the other decimal mark."""
    own = locale.amount_locale
    if column.inferred_type != "amount" or column.format not in AMOUNT_FORMATS:
        return own
    comma = column.format == "decimal_comma"
    if AMOUNT_LOCALES[own] == comma:
        return own
    return COMMA_LOCALE if comma else POINT_LOCALE


def padded(column: Column) -> Expr:
    """What ``parse_date`` and ``parse_datetime`` read for the column: ``col(...)``, or an unpivot's period header with
    the text it lacks around it (``concat("1 ", trim(col("Date")))``)."""
    before, after = column.pad
    if not before and not after:
        return col(column.name)
    return call("concat", *(p for p in (before, call("trim", col(column.name)), after) if p != ""))


def moment(column: Column, fmt: str, locale: Locale) -> Expr:
    """The column's date and time; one without an offset is in the organisation's zone, where that is known."""
    zone = locale.time_zone
    read = padded(column)
    return call("parse_datetime", read, fmt, zone) if zone else call("parse_datetime", read, fmt)


def zoned(spec: CbmField, column: Column) -> bool:
    """Whether what the field holds depends on the time zone its column is read in."""
    if spec.type is FieldType.TIMESTAMP:
        return True
    return spec.type is FieldType.DATE and column.format == ISO_DATETIME_NAME


def value(spec: CbmField, column: Column, locale: Locale, currency: Expr | None) -> Expr | None:
    """The rules' expression for a field of ``spec`` read from ``column``; None where no rule fits (a money field
    without a currency, a date column without a format, a phone without the country's region)."""
    c = col(column.name)
    match spec.type:
        case FieldType.TEXT if spec.semantic == "email":
            return call("email_norm", c)
        case FieldType.TEXT if spec.semantic == "phone":
            region = locale.phone_region
            return call("phone_e164", c, region) if region else None
        case FieldType.TEXT:
            return call("trim", c)
        case FieldType.ENUM:
            return call("lower", call("trim", c))
        case FieldType.COUNTRY | FieldType.CURRENCY:
            return call("upper", call("trim", c))
        case FieldType.BOOL:
            return call("cast", c, Name("bool"))
        case FieldType.INTEGER:
            return call("cast", c, Name("int"))
        case FieldType.DECIMAL:
            return call("parse_amount", c, amount_locale(column, locale))
        case FieldType.MONEY if currency is not None:
            return call("to_minor", call("parse_amount", c, amount_locale(column, locale)), currency)
        case FieldType.DATE:
            fmt, _ = date_format(column)
            if fmt == ISO_DATETIME_NAME:
                return call("local_date", moment(column, fmt, locale), locale.time_zone or UTC)
            return call("parse_date", padded(column), fmt) if fmt else None
        case FieldType.TIMESTAMP:
            fmt, _ = datetime_format(column)
            if fmt is None:  # pragma: no cover - classify.fit gives these no match
                return None
            return moment(column, fmt, locale)
        case _:  # pragma: no cover - classify.fit gives these no match
            return None


def entity_fields(
    entity: EntityDef,
    matches: tuple[Match, ...],
    dataset: Dataset,
    locale: Locale,
    notes: list[str],
    specs: Mapping[str, CbmField] | None = None,
) -> dict[str, FieldProposal]:
    specs = specs or {f.name: f.spec for f in entity.fields}
    matched = {m.field: m for m in matches}
    currency_match = matched.get(CURRENCY)
    currency: Expr | None = None
    if currency_match:
        currency = call("upper", call("trim", col(currency_match.column)))
    elif locale.currency:
        currency = Literal(locale.currency)
    out: dict[str, FieldProposal] = {}
    for match in matches:
        expr = value(specs[match.field], dataset.column(match.column), locale, currency)
        if expr is None:
            notes.append(f"{entity.table}.{match.field}: no rule for column {match.column!r} in this locale")
            continue
        confidence = match.score
        if locale.time_zone is None and zoned(specs[match.field], dataset.column(match.column)):
            confidence = min(confidence, NO_ZONE)
            notes.append(
                f"{entity.table}.{match.field}: times without an offset are read as UTC, as the organisation's "
                "country has more than one time zone"
            )
        out[match.field] = FieldProposal(unparse(expr), confidence)
        if match.recalled is not None:
            notes.append(
                f"{entity.table}.{match.field}: column {match.column!r} {remembered(match.recalled)}"
            )
    has_money = any(specs[f].type is FieldType.MONEY for f in out)
    if has_money and currency is not None and CURRENCY in specs and CURRENCY not in out:
        out[CURRENCY] = FieldProposal(unparse(currency), 1.0)  # the books' currency (business profile)
    return out


def parents(
    target: EntityDef,
    fields: Mapping[str, Mapping[str, FieldProposal]],
    classification: Classification,
    dataset: Dataset,
) -> dict[str, tuple[str, str, float]]:
    """parent entity -> (the target's reference field, the column naming it, the score), for each reference to a
    ``PARENTS`` entity that the draft does not create yet, read from a text column no field reads."""
    taken = {c for entity in fields.values() for f in entity.values() for c in columns_read(f.expr)}
    taken |= {c for key in dataset.foreign for c in key.columns}  # another table's key is nobody's name
    texts = [c for c in dataset.columns if c.inferred_type == "text" and c.name not in taken]
    found: dict[str, tuple[str, str, float]] = {}
    for f in target.fields:
        parent = f.spec.ref
        if f.type is not FieldType.REF or parent not in PARENTS or parent in fields or parent in found:
            continue
        if f.name in fields.get(target.table, {}):  # a link fills it
            continue
        if len(fields) + len(found) > MAX_CHILDREN:
            break
        own = classification.fits.get(parent)
        matched = {m.column: m.score for m in own.matches if m.field == PARENTS[parent]} if own else {}
        said = (f.name.removesuffix("_id"), *f.spec.synonyms)
        best: tuple[float, str] | None = None
        for column in texts:
            score = max(names.score(column.names, said), matched.get(column.name, 0.0))
            if score >= MIN_SCORE and (best is None or score > best[0]):
                best = (score, column.name)
        if best is not None:
            found[parent] = (f.name, best[1], best[0])
            texts = [c for c in texts if c.name != best[1]]
    return found


def _row_key(dataset: Dataset, preferred: list[str]) -> tuple[Expr, float]:
    if dataset.key_held:
        columns = [col(name) for name in dataset.key]
        return call("trim", *columns) if len(columns) == 1 else call("hash_id", *columns), UNIQUE_KEY
    keyish = [c for c in dataset.columns if c.inferred_type != "empty" and _key_like(c)]
    keyish.sort(key=lambda c: (c.name not in preferred, dataset.columns.index(c)))
    for column in keyish:
        if dataset.is_unique(column):
            return call("trim", col(column.name)), UNIQUE_KEY
    for column in keyish:
        filled = column.null_count == 0 and column.distinct_count >= dataset.scanned_rows * 0.9
        if filled and dataset.scanned_rows > 0:
            return call("trim", col(column.name)), REPEATED_KEY
    every = [col(c.name) for c in dataset.columns if c.inferred_type != "empty"]
    return call("hash_id", *every), HASHED_KEY


def source_key(dataset: Dataset, preferred: list[str]) -> tuple[str, float]:
    """The source key: a row's own, and for an unpivoted dataset the row's (among the columns the unpivot keeps,
    counted as profiled) and its period. The key the source declares (a database's, an API's) goes before any guess."""
    u = dataset.unpivot
    if u is None:
        expr, confidence = _row_key(dataset, preferred)
        return unparse(expr), confidence
    rows = replace(u.wide, columns=tuple(c for c in u.wide.columns if c.name not in u.columns))
    expr, confidence = _row_key(rows, preferred)
    return unparse(call("concat", expr, "|", call("trim", col(u.name)))), confidence


def _key_like(column: Column) -> bool:
    """The header's last word says key: ``Member ID``, ``Invoice No``, ``Party Code``."""
    for name in column.names:
        parts = names.words(name).split()
        if parts and parts[-1] in KEY_WORDS:
            return True
    return False


def row_filters(dataset: Dataset) -> tuple[tuple[str, str], ...]:
    """(column, filter) for each text column whose most frequent values include a total's label (subtotal rows)."""
    found = [
        (column.name, unparse(call("regex_match", col(column.name), TOTAL_LABEL)))
        for column in dataset.columns
        if column.inferred_type == "text" and any(TOTAL_TEXT.match(value) for value in column.samples)
    ]
    return tuple(found[:MAX_FILTERS])


def draft(
    classification: Classification, dataset: Dataset, entities: Mapping[str, EntityDef], locale: Locale
) -> Proposal | None:
    """The rule draft, or None when no column names a field of any entity."""
    target = classification.target
    if target is None:
        return None
    notes: list[str] = []
    fit = classification.fits[target]
    fields: dict[str, dict[str, FieldProposal]] = {
        target: entity_fields(entities[target], fit.matches, dataset, locale, notes)
    }
    common = entity_fields(entities[target], fit.common, dataset, locale, notes, MAPPABLE_COMMON)
    fields[target].update({k: v for k, v in common.items() if k not in fields[target]})
    found, said = links.fields(entities[target], dataset.links, dataset, entities)
    fields[target].update(found)
    notes += said
    for child in classification.children:
        entity = entities[child]
        child_fields = {
            f.name: FieldProposal(unparse(ref(target)), 1.0)
            for f in entity.fields
            if f.type is FieldType.REF and f.spec.ref == target
        }
        found, said = links.fields(entity, dataset.links, dataset, entities, child_fields.keys())
        child_fields.update(found)
        child_fields.update(entity_fields(entity, classification.fits[child].matches, dataset, locale, notes))
        missing = [f.name for f in entity.fields if f.spec.required and f.name not in child_fields]
        if missing:  # a child the rows cannot fill would stop the target loading too
            notes.append(f"{child}: not created, as no column fills its required {', '.join(missing)}")
            continue
        notes += said
        fields[child] = child_fields
    for parent, (link, column, score) in parents(entities[target], fields, classification, dataset).items():
        name = PARENTS[parent]
        fields[parent] = {name: FieldProposal(unparse(call("trim", col(column))), score)}
        fields[target][link] = FieldProposal(unparse(ref(parent)), score)
        notes.append(
            f"{parent}: one per row, its {name} from column {column!r}, for {target}.{link}; rows that are one "
            f"{parent} are merged by entity resolution"
        )
    source_pk, key_confidence = source_key(dataset, [m.column for m in fit.matches])
    if key_confidence < UNIQUE_KEY:
        notes.append("source key: no filled, unique key-like column; check how rows are told apart")
    if dataset.unpivot is not None:
        u = dataset.unpivot
        notes.append(
            f"unpivot: {len(u.columns)} columns named like periods ({u.columns[0]!r} to {u.columns[-1]!r}) become "
            f"rows, {u.name!r} holding each one's header and {u.value!r} its cell; check what the cells are"
        )
    filters = row_filters(dataset)
    for column, _ in filters:
        notes.append(f"row filter: rows whose {column!r} is only a total's label are left out (subtotals)")
    return Proposal(
        proposer=PROPOSER,
        target=target,
        children=tuple(e for e in fields if e != target)[:MAX_CHILDREN],
        source_pk=source_pk,
        key_confidence=key_confidence,
        entity_confidence=classification.confidence,
        fields=fields,
        notes=tuple(notes),
        row_filters=tuple(f for _, f in filters),
        unpivot=dataset.unpivot,
    )

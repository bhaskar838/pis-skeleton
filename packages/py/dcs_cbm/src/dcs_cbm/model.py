"""The Canonical Business Model as code (SPEC §6.3, ADR-0041).

An entity is a Pydantic model whose fields are the business fields a Mapping Spec may write. Each field carries its
CBM metadata in ``Annotated`` (``text``, ``enum``, ``money`` ... below): description, synonyms for mapping, PII class,
whether tools commonly need it. ``build`` checks every entity and expands it into stored columns:

* the common columns of §6.3 (``id``, ``source_refs``, ``attributes``, source timestamps, lineage, ``dq_score``,
  ``is_deleted``), plus ``valid_from``, ``valid_to`` and ``is_current`` on dimensions (SCD-2 history);
* a money field ``<x>_minor`` gets ``<x>_base_minor`` (the amount in the organisation's base currency) and the entity
  gets ``fx_rate_to_base`` next to its ``currency`` field;
* a secret field ``<x>`` (PAN, Aadhaar-like numbers, bank accounts; §8.6) is stored as ``<x>_enc`` (encrypted with the
  tenant key), ``<x>_hmac`` (keyed hash, for matching) and ``<x>_hint`` (last characters, for display).

``dcs_cbm.codegen`` turns the built model into the tenant migration, the field dictionary, the ``engine_api_v1`` views
and the TypeScript types. Nothing here touches a database.
"""

from __future__ import annotations

import datetime as dt
import decimal as dec
import re
import types
import typing
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, ClassVar, Literal, TypeVar
from uuid import UUID

from pydantic import BaseModel, ConfigDict

NAME = re.compile(r"^[a-z][a-z0-9_]*$")
# PostgreSQL's reserved key words (Appendix C): quoted wherever they name a table or column (``order`` in P2-T2b).
_RESERVED_WORDS = """
    all analyse analyze and any array as asc asymmetric authorization binary both case cast check collate
    collation column concurrently constraint create cross current_catalog current_date current_role current_schema
    current_time current_timestamp current_user default deferrable desc distinct do else end except false fetch for
    foreign freeze from full grant group having ilike in initially inner intersect into is isnull join lateral
    leading left like limit localtime localtimestamp natural not notnull null offset on only or order outer overlaps
    placing primary references returning right select session_user similar some symmetric system_user table
    tablesample then to trailing true union unique user using variadic verbose when where window with"""
RESERVED = frozenset(_RESERVED_WORDS.split())
MAX_TABLE = 40  # leaves room for generated index and constraint names within Postgres' 63 characters
MAX_IDENTIFIER = 63
MAX_DESCRIPTION = 400


class CbmError(ValueError):
    """The model breaks a rule. ``problems`` lists every rule broken, one line each."""

    def __init__(self, problems: list[str]) -> None:
        super().__init__("; ".join(problems))
        self.problems = problems


class Domain(StrEnum):
    """The eleven domains of §6.3."""

    PARTY = "party"
    SALES = "sales"
    COMMERCE = "commerce"
    FINANCE = "finance"
    MARKETING = "marketing"
    WEB = "web"
    SUPPORT = "support"
    PEOPLE = "people"
    OPERATIONS = "operations"
    COMMUNICATION = "communication"
    GENERIC = "generic"


class EntityKind(StrEnum):
    DIMENSION = "dimension"  # things that change over time: SCD-2 history (valid_from, valid_to, is_current)
    FACT = "fact"  # things that happened: one row per event, no history


class Pii(StrEnum):
    NONE = "none"
    PII = "pii"  # personal data: left out of engine_api_v1, masked before any prompt (§6.4)
    SENSITIVE = "sensitive_pii"  # encrypted per field, never in views, no values in prompts (§8.6)


class FieldType(StrEnum):
    TEXT = "text"
    ENUM = "enum"
    BOOL = "bool"
    INTEGER = "integer"
    DECIMAL = "decimal"
    DATE = "date"
    TIMESTAMP = "timestamp"
    COUNTRY = "country"  # ISO 3166-1 alpha-2, upper case
    CURRENCY = "currency"  # ISO 4217, upper case
    REF = "ref"  # the id of another core row
    MONEY = "money"  # integer minor units (paise, cents) in the row's ``currency``
    SECRET = "secret"  # noqa: S105  (a field type, not a password): sensitive identifier, encrypted per field


# The Python annotation each field type needs (``X | None``; enums use ``Literal[...] | None``).
PYTHON_TYPES: dict[FieldType, type] = {
    FieldType.TEXT: str,
    FieldType.BOOL: bool,
    FieldType.INTEGER: int,
    FieldType.DECIMAL: dec.Decimal,
    FieldType.DATE: dt.date,
    FieldType.TIMESTAMP: dt.datetime,
    FieldType.COUNTRY: str,
    FieldType.CURRENCY: str,
    FieldType.REF: UUID,
    FieldType.MONEY: int,
    FieldType.SECRET: str,
}

# TypeScript types of stored columns as the API returns them (numeric as a string keeps every digit).
TS_TYPES: dict[str, str] = {
    "uuid": "string",
    "text": "string",
    "boolean": "boolean",
    "bigint": "number",
    "numeric": "string",
    "date": "string",
    "timestamptz": "string",
    "char": "string",
    "bytea": "string",
    "jsonb": "unknown",
}


@dataclass(frozen=True)
class CbmField:
    """CBM metadata of one business field (use the constructors below, not this class)."""

    type: FieldType
    description: str
    synonyms: tuple[str, ...] = ()
    pii: Pii = Pii.NONE
    needed: bool = False  # tools commonly need it: the DRP reports its completeness (§17.3)
    required: bool = False  # a row without it goes to core_quarantine
    semantic: str | None = None  # the semantic type profiling detects for it (email, phone, gstin ...)
    ref: str | None = None  # REF: the table of the entity it points to
    precision: int | None = None  # DECIMAL
    scale: int | None = None  # DECIMAL


def _field(
    kind: FieldType,
    description: str,
    synonyms: Iterable[str],
    pii: Pii,
    needed: bool,
    required: bool,
    semantic: str | None,
    **extra: Any,
) -> CbmField:
    return CbmField(kind, description, tuple(synonyms), pii, needed, required, semantic, **extra)


def text(
    description: str,
    *,
    synonyms: Iterable[str] = (),
    pii: Pii = Pii.NONE,
    needed: bool = False,
    required: bool = False,
    semantic: str | None = None,
) -> CbmField:
    return _field(FieldType.TEXT, description, synonyms, pii, needed, required, semantic)


def enum(
    description: str,
    *,
    synonyms: Iterable[str] = (),
    pii: Pii = Pii.NONE,
    needed: bool = False,
    required: bool = False,
    semantic: str | None = None,
) -> CbmField:
    """The values come from the field's ``Literal[...]`` annotation."""
    return _field(FieldType.ENUM, description, synonyms, pii, needed, required, semantic)


def boolean(
    description: str,
    *,
    synonyms: Iterable[str] = (),
    pii: Pii = Pii.NONE,
    needed: bool = False,
    required: bool = False,
) -> CbmField:
    return _field(FieldType.BOOL, description, synonyms, pii, needed, required, None)


def integer(
    description: str,
    *,
    synonyms: Iterable[str] = (),
    pii: Pii = Pii.NONE,
    needed: bool = False,
    required: bool = False,
    semantic: str | None = None,
) -> CbmField:
    return _field(FieldType.INTEGER, description, synonyms, pii, needed, required, semantic)


def decimal(
    description: str,
    *,
    precision: int | None = None,
    scale: int | None = None,
    synonyms: Iterable[str] = (),
    pii: Pii = Pii.NONE,
    needed: bool = False,
    required: bool = False,
    semantic: str | None = None,
) -> CbmField:
    return _field(
        FieldType.DECIMAL,
        description,
        synonyms,
        pii,
        needed,
        required,
        semantic,
        precision=precision,
        scale=scale,
    )


def date(
    description: str,
    *,
    synonyms: Iterable[str] = (),
    pii: Pii = Pii.NONE,
    needed: bool = False,
    required: bool = False,
    semantic: str | None = None,
) -> CbmField:
    return _field(FieldType.DATE, description, synonyms, pii, needed, required, semantic)


def timestamp(
    description: str,
    *,
    synonyms: Iterable[str] = (),
    pii: Pii = Pii.NONE,
    needed: bool = False,
    required: bool = False,
) -> CbmField:
    return _field(FieldType.TIMESTAMP, description, synonyms, pii, needed, required, None)


def country(
    description: str, *, synonyms: Iterable[str] = (), needed: bool = False, required: bool = False
) -> CbmField:
    return _field(FieldType.COUNTRY, description, synonyms, Pii.NONE, needed, required, "country")


def currency(
    description: str, *, synonyms: Iterable[str] = (), needed: bool = False, required: bool = False
) -> CbmField:
    return _field(FieldType.CURRENCY, description, synonyms, Pii.NONE, needed, required, "currency")


def ref(
    target: str,
    description: str,
    *,
    synonyms: Iterable[str] = (),
    needed: bool = False,
    required: bool = False,
) -> CbmField:
    """A link to another core row (``ref(entity)`` in the Transform DSL). Indexed; no foreign key, because rows of
    different entities load in any order and entity resolution (P7) merges IDs."""
    return _field(FieldType.REF, description, synonyms, Pii.NONE, needed, required, None, ref=target)


def money(
    description: str,
    *,
    synonyms: Iterable[str] = (),
    needed: bool = False,
    required: bool = False,
) -> CbmField:
    """An amount in minor units; the name ends in ``_minor`` and the entity has a ``currency`` field."""
    return _field(FieldType.MONEY, description, synonyms, Pii.NONE, needed, required, "amount")


def secret(
    description: str,
    *,
    synonyms: Iterable[str] = (),
    needed: bool = False,
    required: bool = False,
    semantic: str | None = None,
) -> CbmField:
    """A sensitive identifier (§8.6): encrypted with the tenant key, never in views or prompts."""
    return _field(FieldType.SECRET, description, synonyms, Pii.SENSITIVE, needed, required, semantic)


@dataclass(frozen=True)
class EntityMeta:
    table: str
    domain: Domain
    kind: EntityKind
    label: str
    description: str
    synonyms: tuple[str, ...]


class CoreEntity(BaseModel):
    """Base of every CBM entity. Subclasses declare business fields only; ``build`` adds the common columns."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    __cbm__: ClassVar[EntityMeta]


E = TypeVar("E", bound=type[CoreEntity])


def entity(
    table: str,
    *,
    domain: Domain,
    kind: EntityKind,
    label: str,
    description: str,
    synonyms: Iterable[str] = (),
) -> Callable[[E], E]:
    """Class decorator: the table name and entity-level metadata."""

    def wrap(cls: E) -> E:
        cls.__cbm__ = EntityMeta(table, domain, kind, label, description, tuple(synonyms))
        return cls

    return wrap


# ------------------------------------------------------------------------------------------------ stored columns

Origin = Literal["common", "field", "derived"]


@dataclass(frozen=True)
class Column:
    """One stored column of a core table."""

    name: str
    sql_type: str
    description: str
    origin: Origin
    field: str | None = None  # the business field it stores (origin "field" or "derived")
    not_null: bool = False
    default: str | None = None
    check: str | None = None  # SQL boolean expression over the column
    values: tuple[str, ...] = ()  # enum values (the check is ``name IN (...)``)
    pii: Pii = Pii.NONE
    api: bool = True  # returned by the API and in the TS row type (encrypted values and their hashes are not)
    ts_type: str = "string"

    @property
    def view_eligible(self) -> bool:
        """May appear in ``engine_api_v1``: business data without personal data (§11.2)."""
        return self.origin != "common" and self.pii is Pii.NONE


def _common(name: str, sql_type: str, description: str, **kw: Any) -> Column:
    return Column(name, sql_type, description, "common", ts_type=_ts(sql_type), **kw)


def _ts(sql_type: str) -> str:
    return TS_TYPES[sql_type.split("(", 1)[0]]


ID = _common("id", "uuid", "DCS golden ID of the record.", not_null=True)
COMMON_HEAD: tuple[Column, ...] = (ID,)
COMMON_TAIL: tuple[Column, ...] = (
    _common(
        "source_refs",
        "jsonb",
        "Every source record merged into this row: [{source_id, stream, source_pk}].",
        not_null=True,
        default="'[]'::jsonb",
        check="jsonb_typeof(source_refs) = 'array'",
    ),
    _common(
        "attributes",
        "jsonb",
        "Source fields kept without a CBM field (no data is lost).",
        not_null=True,
        default="'{}'::jsonb",
        check="jsonb_typeof(attributes) = 'object'",
    ),
    _common("src_created_at", "timestamptz", "When the source created the record."),
    _common("src_updated_at", "timestamptz", "When the source last changed the record."),
)
SCD: tuple[Column, ...] = (
    _common("valid_from", "timestamptz", "Start of this version of the record.", not_null=True),
    _common("valid_to", "timestamptz", "End of this version; empty while it is current."),
    _common("is_current", "boolean", "This is the current version.", not_null=True, default="true"),
)
LINEAGE: tuple[Column, ...] = (
    _common("ingested_at", "timestamptz", "When DCS loaded this version.", not_null=True, default="now()"),
    _common("tps_version", "text", "Tenant Pipeline Spec version that produced the row.", not_null=True),
    _common("batch_id", "uuid", "Ingestion batch the row came from.", not_null=True),
    _common(
        "dq_score",
        "numeric(4,3)",
        "Row-level data quality, 0 to 1.",
        check="dq_score >= 0 AND dq_score <= 1",
    ),
    _common("is_deleted", "boolean", "Deleted in the source.", not_null=True, default="false"),
)
COMMON_NAMES = frozenset(c.name for c in (*COMMON_HEAD, *COMMON_TAIL, *SCD, *LINEAGE)) | {"fx_rate_to_base"}
# Common columns a Mapping Spec may write, described like business fields (the loader sets the rest).
MAPPABLE_COMMON: dict[str, CbmField] = {
    "src_created_at": timestamp(
        "When the source created the record.",
        synonyms=("created at", "created on", "created date", "creation date", "entry date"),
    ),
    "src_updated_at": timestamp(
        "When the source last changed the record.",
        synonyms=("updated at", "modified on", "last modified", "last updated", "modified date"),
    ),
    "is_deleted": boolean("Deleted in the source.", synonyms=("deleted", "is deleted", "void")),
}
# The first columns of every engine_api_v1 view (business columns follow).
VIEW_HEAD = ("id", "src_created_at", "src_updated_at", "dq_score")
SECRET_SUFFIXES = ("_enc", "_hmac", "_hint")
DERIVED_SUFFIXES = ("_base_minor", *SECRET_SUFFIXES)


@dataclass(frozen=True)
class FieldDef:
    name: str
    spec: CbmField
    values: tuple[str, ...]  # ENUM
    columns: tuple[Column, ...]  # stored columns, the field's own first

    @property
    def type(self) -> FieldType:
        return self.spec.type


@dataclass(frozen=True)
class EntityDef:
    meta: EntityMeta
    model: type[CoreEntity]
    fields: tuple[FieldDef, ...]
    columns: tuple[Column, ...]  # table order: id, business columns, common columns

    @property
    def table(self) -> str:
        return self.meta.table

    @property
    def is_dimension(self) -> bool:
        return self.meta.kind is EntityKind.DIMENSION

    def column(self, name: str) -> Column:
        return next(c for c in self.columns if c.name == name)

    def field(self, name: str) -> FieldDef:
        return next(f for f in self.fields if f.name == name)


@dataclass(frozen=True)
class Cbm:
    entities: tuple[EntityDef, ...]

    def entity(self, table: str) -> EntityDef:
        found = next((e for e in self.entities if e.table == table), None)
        if found is None:
            raise KeyError(table)
        return found

    @property
    def tables(self) -> tuple[str, ...]:
        return tuple(e.table for e in self.entities)


# ------------------------------------------------------------------------------------------------ building


def qi(name: str) -> str:
    """A table or column name as SQL: quoted only when it is a reserved word (names are checked lower snake case)."""
    return f'"{name}"' if name in RESERVED else name


def _sql_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _optional_arg(annotation: Any) -> Any | None:
    """``X`` for ``X | None``; ``None`` for anything else."""
    if typing.get_origin(annotation) not in (typing.Union, types.UnionType):
        return None
    args = [a for a in typing.get_args(annotation) if a is not type(None)]
    if len(args) != 1 or len(typing.get_args(annotation)) != 2:
        return None
    return args[0]


def _check_text(where: str, description: str, synonyms: tuple[str, ...], problems: list[str]) -> None:
    if not description.strip() or len(description) > MAX_DESCRIPTION:
        problems.append(f"{where}: the description must have 1 to {MAX_DESCRIPTION} characters")
    for s in synonyms:
        if not s or s != s.strip() or s != s.lower():
            problems.append(f"{where}: synonym {s!r} must be lower case without outer spaces")
    if len(set(synonyms)) != len(synonyms):
        problems.append(f"{where}: duplicate synonyms")


def _field_columns(name: str, spec: CbmField, values: tuple[str, ...]) -> tuple[Column, ...]:
    desc = spec.description
    kind = spec.type
    if kind is FieldType.MONEY:
        base = name.removesuffix("_minor")
        return (
            Column(name, "bigint", desc, "field", name, pii=spec.pii, ts_type="number"),
            Column(
                f"{base}_base_minor",
                "bigint",
                f"{desc} In the organisation's base currency (minor units); empty until a rate is known.",
                "derived",
                name,
                ts_type="number",
            ),
        )
    if kind is FieldType.SECRET:
        return (
            Column(
                f"{name}_enc",
                "bytea",
                f"{desc} Encrypted with the tenant key.",
                "derived",
                name,
                pii=Pii.SENSITIVE,
                api=False,
            ),
            Column(
                f"{name}_hmac",
                "text",
                f"{desc} Keyed hash, for matching without decrypting.",
                "derived",
                name,
                pii=Pii.SENSITIVE,
                api=False,
            ),
            Column(
                f"{name}_hint",
                "text",
                f"{desc} Last characters only, for display.",
                "derived",
                name,
                pii=Pii.PII,
            ),
        )
    sql, check, ts = {
        FieldType.TEXT: ("text", None, "string"),
        FieldType.ENUM: ("text", f"{qi(name)} IN ({', '.join(_sql_literal(v) for v in values)})", ""),
        FieldType.BOOL: ("boolean", None, "boolean"),
        FieldType.INTEGER: ("bigint", None, "number"),
        FieldType.DECIMAL: (
            f"numeric({spec.precision},{spec.scale})" if spec.precision is not None else "numeric",
            None,
            "string",
        ),
        FieldType.DATE: ("date", None, "string"),
        FieldType.TIMESTAMP: ("timestamptz", None, "string"),
        FieldType.COUNTRY: ("char(2)", f"{qi(name)} ~ '^[A-Z]{{2}}$'", "string"),
        FieldType.CURRENCY: ("char(3)", f"{qi(name)} ~ '^[A-Z]{{3}}$'", "string"),
        FieldType.REF: ("uuid", None, "string"),
    }[kind]
    if kind is FieldType.ENUM:
        ts = " | ".join(f'"{v}"' for v in values)
    own = Column(name, sql, desc, "field", name, check=check, values=values, pii=spec.pii, ts_type=ts)
    if kind is FieldType.CURRENCY and name == "currency":
        fx = Column(
            "fx_rate_to_base",
            "numeric(18,8)",
            "Rate from this row's currency to the organisation's base currency; empty until a rate is known.",
            "derived",
            name,
            check="fx_rate_to_base > 0",
            ts_type="string",
        )
        return (own, fx)
    return (own,)


def _build_entity(cls: type[CoreEntity], tables: frozenset[str], problems: list[str]) -> EntityDef | None:
    meta = getattr(cls, "__cbm__", None)
    if not isinstance(meta, EntityMeta):
        problems.append(f"{cls.__name__}: missing the @entity decorator")
        return None
    t = meta.table
    if not NAME.match(t) or len(t) > MAX_TABLE:
        problems.append(f"{t}: table names are lower snake case, at most {MAX_TABLE} characters")
    if not meta.label.strip():
        problems.append(f"{t}: the label is empty")
    _check_text(t, meta.description, meta.synonyms, problems)

    fields: list[FieldDef] = []
    for name, info in cls.model_fields.items():
        where = f"{t}.{name}"
        specs = [m for m in info.metadata if isinstance(m, CbmField)]
        if len(specs) != 1:
            problems.append(f"{where}: needs exactly one CBM field description in Annotated[...]")
            continue
        spec = specs[0]
        if not NAME.match(name):
            problems.append(f"{where}: field names are lower snake case")
        if name in COMMON_NAMES:
            problems.append(f"{where}: the name is a common column")
        if name.endswith(DERIVED_SUFFIXES):
            problems.append(f"{where}: names ending in {', '.join(DERIVED_SUFFIXES)} are reserved")
        if info.default is not None or info.default_factory is not None:
            problems.append(f"{where}: business fields default to None")
        _check_text(where, spec.description, spec.synonyms, problems)
        if spec.semantic is not None and not NAME.match(spec.semantic):
            problems.append(f"{where}: semantic types are lower snake case")

        inner = _optional_arg(info.annotation)
        values: tuple[str, ...] = ()
        if spec.type is FieldType.ENUM:
            if inner is None or typing.get_origin(inner) is not Literal:
                problems.append(f"{where}: an enum is annotated Literal[...] | None")
            else:
                values = typing.get_args(inner)
                if not values or not all(isinstance(v, str) and NAME.match(v) for v in values):
                    problems.append(f"{where}: enum values are lower snake case strings")
        elif inner is not PYTHON_TYPES[spec.type]:
            problems.append(
                f"{where}: a {spec.type} field is annotated {PYTHON_TYPES[spec.type].__name__} | None"
            )

        if spec.type is FieldType.MONEY:
            if not name.endswith("_minor") or name == "_minor":
                problems.append(f"{where}: money fields end in _minor")
            elif "currency" not in cls.model_fields:
                problems.append(f"{where}: an entity with money needs a currency field")
        if spec.type is FieldType.CURRENCY and name != "currency":
            problems.append(f"{where}: the currency field is named currency")
        if spec.type is FieldType.REF:
            if spec.ref not in tables:
                problems.append(f"{where}: refers to {spec.ref!r}, which is not a CBM entity")
            if not name.endswith("_id"):
                problems.append(f"{where}: ref fields end in _id")
        if (spec.type is FieldType.SECRET) != (spec.pii is Pii.SENSITIVE):
            problems.append(f"{where}: sensitive personal data is stored only in secret fields (§8.6)")
        if spec.type is FieldType.DECIMAL and spec.precision is not None:
            scale = spec.scale or 0
            if not 1 <= spec.precision <= 38 or not 0 <= scale <= spec.precision:
                problems.append(f"{where}: precision 1 to 38 and scale 0 to precision")
        fields.append(FieldDef(name, spec, values, _field_columns(name, spec, values)))

    if not fields:
        problems.append(f"{t}: an entity needs at least one business field")
    tail = (*COMMON_TAIL, *(SCD if meta.kind is EntityKind.DIMENSION else ()), *LINEAGE)
    columns = (*COMMON_HEAD, *(c for f in fields for c in f.columns), *tail)
    # Column names cannot clash: derived suffixes and common names are reserved above (Literal removes repeats).
    for n in (c.name for c in columns):
        if len(f"{t}_{n}_check") > MAX_IDENTIFIER:
            problems.append(f"{t}.{n}: the name is too long for its constraint and index names")
    return EntityDef(meta, cls, tuple(fields), columns)


def build(classes: Iterable[type[CoreEntity]]) -> Cbm:
    """Check every entity and expand it into stored columns; raise ``CbmError`` listing every problem."""
    classes = tuple(classes)
    problems: list[str] = []
    tables = [getattr(c, "__cbm__", None) for c in classes]
    names = [m.table for m in tables if isinstance(m, EntityMeta)]
    for dup in sorted({n for n in names if names.count(n) > 1}):
        problems.append(f"{dup}: two entities use this table name")
    built = [_build_entity(cls, frozenset(names), problems) for cls in classes]
    if problems:
        raise CbmError(problems)
    return Cbm(tuple(e for e in built if e is not None))

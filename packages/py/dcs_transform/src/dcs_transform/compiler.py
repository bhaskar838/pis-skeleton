"""Compile an accepted Mapping Spec into one DuckDB query per entity (P2-T9b1, ADR-0046).

The spec is checked against its contract and the CBM field dictionary, then every expression is type-checked by
``dcs_dsl`` against its field (all Bronze columns are text). Each entity the spec writes (the target, then each child
mapping) gets one query over the dataset's Bronze Parquet parts. It returns one *stage row* per source row:

``id, source_pk, row_no, locator, reasons, shown, attr_values, v_<field> ...``

* ``id``: the deterministic core ID (ADR-0045). ``ref(entity)`` in a child mapping is the ID of the row the same
  source row creates in ``entity``, which this spec must also create.
* ``reasons``: why the row goes to ``core_quarantine`` instead of ``core``; empty when it loads (codes below).
* ``shown``: for a quarantined row, the fields as read, as text, so a reviewer sees what failed.
* ``attr_values``: the values of ``attribute_keys``. The target also keeps every Bronze column that no expression
  reads, under its own name, so no source value is lost (§6.3).

A child row is created only when one of its fields that reads the source has a value (a member without a plan has
no membership, even when the child mapping also sets a constant); a child mapping that reads no column creates one row
per source row.

A v2 spec (ADR-0065) may unpivot: its wide columns become rows (one per source row and column whose cell is not
blank) before anything else reads the dataset, with the header in the ``name`` column and the cell in ``value``; the
source key must read ``name``, and the locator gets ``,column="<header>"``. Its lookups read other datasets of the
tenant: each lookup is a table made from the dataset's Bronze (``CompiledSpec.stage_lookups``, before the entity
queries), and its value a column computed once per row before the expressions read it (``dcs_dsl.with_lookups``).

A carried version (a stream's later batch keeping its mapping, plan D9, ADR-0120) compiles ``sparse``: a column it
reads that the dataset's Bronze lacks reads as null, since an API batch's Bronze has only the fields its records hold
(a batch of failed payments has no ``fee``). Whether the version may still load is the dry run's to say.

A v3 spec (ADR-0193) may refer to a record that another stream of its source makes, or another row of its own:
``ref_of(entity, "stream", key)`` is the core ID which that stream's mapping gives the row whose source key is ``key``.
The ID is computed, never looked up, so the order of the loads does not matter; a key with a blank part refers to
nothing. The key must be made as that mapping makes its own (``dcs_dsl.key_shape``). Where the stream's live mapping
(``parents``) makes no such record, a trial names it as a problem, and a load leaves the reference empty and says so
(``CompiledSpec.broken``): it never points at a record that cannot be. A link alone makes no child row, and its columns
are kept with the target's attributes, as the ID cannot be read back.

Protected values (§8.6, ADR-0069) are staged as read and protected by the loader (``dcs_transform.protect``) before
they reach Postgres, and are never ``shown``: a secret field, and every personal field, attribute and source key of a
pseudonymous entity (``PSEUDONYMOUS``; nothing of its rows is shown). The entities of one spec share the source key,
so it is protected for all of them when the spec creates a pseudonymous entity or the key reads a column that a
secret field reads. Their IDs (and so their ``ref`` values) are then made from a keyed source key (``ids.keyed_pk``):
the query's last parameter is the tenant's identity key, which ``EntityPlan.arguments`` adds and ``document`` never
holds. Any other field that reads a secret field's column is refused, as it would store the value in clear.

Quarantine codes: ``missing_key`` (the source key is empty), ``duplicate_key`` (a later row has the same key; the
last row wins), ``unreadable:<field>`` (a source value is there but a typed field came out empty: a date, number or
yes/no that does not parse), ``not_allowed:<field>`` (not one of an enum's values, not an ISO country or currency
code), ``out_of_range:<field>`` (too many digits for the column), ``required:<field>`` (a required field is empty).

Values are bound parameters and column names quoted identifiers, as everywhere in ``dcs_dsl``; nothing in the spec is
evaluated by Python. The model's output reaches this module only as a spec that passed the contract (plan D4).
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from dcs_cbm.model import MAPPABLE_COMMON, SECRET_SUFFIXES, CbmField, EntityDef, FieldType, Pii
from dcs_contracts.mapping_spec import ATTRIBUTE, LIVE, VERSIONS, WITH_LINKS, mapping_spec_errors
from dcs_dsl import (
    DUCKDB,
    Call,
    DslError,
    DslType,
    Expr,
    Literal,
    Lookup,
    Params,
    Reference,
    check,
    for_field,
    key_shape,
    lookup_table,
    parse,
    reference,
    to_sql,
    unparse,
    with_lookups,
)
from dcs_dsl.sql import quote_ident, quote_text
from dcs_transform.ids import hash_sql, keyed_sql, uuid_sql

if TYPE_CHECKING:
    import duckdb

    from dcs_transform.protect import Keys

ROW_NUMBER = "__dcs_row_number"
LOCATOR = "__dcs_source_locator"
POSITION = "__dcs_unpivot_position"  # which of the unpivot's columns a row came from, 1 to n
RESERVED_PREFIX = "__dcs_"
COMPILER_VERSION = "dcs_transform/1"
PSEUDONYMOUS = frozenset(
    {"employee"}
)  # §8.6: personal fields, attributes and keys become pseudonyms (ADR-0069)
PK = quote_ident("__dcs_pk")
DUP = quote_ident("__dcs_dup")

# Stage column types in Postgres, per DSL type (the core column may be narrower: checked before loading).
PG_TYPES: dict[DslType, str] = {
    DslType.TEXT: "text",
    DslType.INT: "bigint",
    DslType.DECIMAL: "numeric",
    DslType.BOOL: "boolean",
    DslType.DATE: "date",
    DslType.TIMESTAMP: "timestamptz",
    DslType.UUID: "uuid",
}
# Typed fields: a value in the source that comes out empty did not parse.
PARSED = frozenset({DslType.INT, DslType.DECIMAL, DslType.BOOL, DslType.DATE, DslType.TIMESTAMP})
CODES = {FieldType.COUNTRY: "^[A-Z]{2}$", FieldType.CURRENCY: "^[A-Z]{3}$"}


class TransformError(ValueError):
    """The spec cannot be compiled for this dataset; ``problems`` says why, one line each."""

    def __init__(self, problems: list[str]) -> None:
        super().__init__("; ".join(problems))
        self.problems = problems


class Protect(StrEnum):
    SECRET = "secret"  # noqa: S105 - a kind of field: encrypted, matched by a keyed hash, shown by its last characters
    PSEUDONYM = "pseudonym"  # a keyed pseudonym; the value goes to core.pii_vault


@dataclass(frozen=True)
class StagedField:
    name: str  # the core column: a business field or a mappable common column
    type: DslType
    protect: Protect | None = None

    @property
    def stage(self) -> str:
        return f"v_{self.name}"

    @property
    def pg_type(self) -> str:
        return PG_TYPES[self.type]

    @property
    def columns(self) -> tuple[tuple[str, str], ...]:
        """The Postgres stage columns it fills, with their types: a secret field fills one per core column."""
        if self.protect is Protect.SECRET:
            return tuple(
                (self.stage + s, t) for s, t in zip(SECRET_SUFFIXES, ("bytea", "text", "text"), strict=True)
            )
        return ((self.stage, self.pg_type),)


@dataclass(frozen=True)
class EntityPlan:
    entity: EntityDef
    fields: tuple[StagedField, ...]  # also the order of the ``shown`` array
    attribute_keys: tuple[str, ...]
    sql: str  # parameters $1..$n are ``params``; $n+1 is the list of local Parquet files; $n+2 the identity key
    params: tuple[Any, ...]
    keyed: bool = False  # the query reads the identity key: an ID made from a keyed source key
    protect_key: bool = False  # the source key becomes a pseudonym
    protect_attributes: bool = False  # so does every attribute value (a pseudonymous entity)

    @property
    def table(self) -> str:
        return self.entity.table

    @property
    def protected(self) -> bool:
        """The loader protects something of its rows (``dcs_transform.protect``): it needs the tenant's keys."""
        return (
            self.keyed or self.protect_key or self.protect_attributes or any(f.protect for f in self.fields)
        )

    def arguments(self, files: Sequence[str], keys: Keys | None = None) -> list[Any]:
        """The query's arguments over the local Parquet ``files``."""
        if not self.keyed:
            return [*self.params, list(files)]
        if keys is None:
            raise TransformError([f"{self.table}: its IDs are keyed (§8.6): the tenant's keys are needed"])
        return [*self.params, list(files), keys.identity.hex()]


@dataclass(frozen=True)
class LookupPlan:
    """A table that lookups read, made from a dataset's Bronze parts before the entity queries run."""

    relation: str  # the table's name (``dcs_dsl.lookup_relation``)
    dataset_id: str
    sql: str  # $1 is the list of the dataset's local Parquet files


@dataclass(frozen=True)
class ParentSpec:
    """What a stream's mapping makes, as far as references to its records depend on it (ADR-0193)."""

    entities: frozenset[str]
    key: str  # how it makes its source key (``dcs_dsl.key_shape``)
    keyed: bool  # its IDs are made from a keyed source key

    def makes(self, entity: str, key: Expr, keyed: bool) -> bool:
        """Whether ``ref_of(entity, ..., key)`` is the ID of a record it makes, for some row of its stream."""
        return entity in self.entities and self.key == key_shape(key) and self.keyed == keyed


@dataclass(frozen=True)
class CompiledSpec:
    entities: tuple[EntityPlan, ...]  # the target first
    lookups: tuple[LookupPlan, ...] = ()
    broken: tuple[
        str, ...
    ] = ()  # the fields left empty: the record they refer to is made otherwise now, or not at all

    @property
    def lookup_datasets(self) -> tuple[str, ...]:
        """The datasets the lookups read, in order: their Bronze parts go to ``stage_lookups``."""
        return tuple(dict.fromkeys(lk.dataset_id for lk in self.lookups))

    def stage_lookups(self, con: duckdb.DuckDBPyConnection, files: Mapping[str, Sequence[str]]) -> None:
        """Make the tables the lookups read on ``con``, from each dataset's local Bronze parts (by dataset ID)."""
        for lk in self.lookups:
            paths = list(files.get(lk.dataset_id, ()))
            if not paths:
                raise TransformError([f"/lookups: no Bronze parts of the dataset {lk.dataset_id}"])
            con.execute(f"CREATE TEMP TABLE {quote_ident(lk.relation)} AS {lk.sql}", [paths])

    def document(self) -> dict[str, Any]:
        """What ``mapping.mapping_spec.compiled`` keeps: the queries and their values."""
        doc: dict[str, Any] = {
            "compiler": COMPILER_VERSION,
            "entities": [
                {"entity": p.table, "sql": p.sql, "params": [_json_value(v) for v in p.params]}
                for p in self.entities
            ],
        }
        if self.lookups:
            doc["lookups"] = [
                {"relation": lk.relation, "dataset_id": lk.dataset_id, "sql": lk.sql} for lk in self.lookups
            ]
        return doc


def _json_value(value: Any) -> Any:
    return value if value is None or isinstance(value, bool | int | str) else str(value)


@dataclass(frozen=True)
class _Field:
    name: str
    spec: CbmField
    expr: Expr
    where: str
    protect: Protect | None = None
    ref: Reference | None = None  # what it refers to, when its expression is a reference


@dataclass(frozen=True)
class _Link:
    """A reference to another stream's record: the SQL of the source key it names, and of that stream."""

    entity: str
    stream: str
    key: str
    keyed: bool


@dataclass(frozen=True)
class _Value:
    field: StagedField
    sql: str
    used: tuple[str, ...]  # the Bronze columns its value is read from (``values_in``)
    link: _Link | None = None  # where the record it refers to is another stream's
    refers: bool = False  # it is such a reference, even one left empty


@dataclass(frozen=True)
class _Unpivot:
    columns: tuple[str, ...]
    name: str
    value: str


def columns_in(node: Expr) -> Iterator[str]:
    """The Bronze columns an expression reads (the arguments of ``col``)."""
    if isinstance(node, Call):
        first = node.args[0] if len(node.args) == 1 else None
        if node.name == "col" and isinstance(first, Literal) and isinstance(first.value, str):
            yield first.value
        for arg in node.args:
            yield from columns_in(arg)


def values_in(node: Expr) -> Iterator[str]:
    """The Bronze columns a field's value is read from: ``columns_in``, except a ``to_minor``'s currency, which says
    how to read the amount, not whether there is one (a failed payment's blank fee next to its currency is no fee)."""
    if isinstance(node, Call) and node.name == "to_minor" and len(node.args) == 2:
        yield from values_in(node.args[0])
        return
    if isinstance(node, Call):
        first = node.args[0] if len(node.args) == 1 else None
        if node.name == "col" and isinstance(first, Literal) and isinstance(first.value, str):
            yield first.value
        for arg in node.args:
            yield from values_in(arg)


def _col(name: str) -> str:
    return f"{DUCKDB.fn('col')}({quote_ident(name)})"


def _list(items: Sequence[str]) -> str:
    return f"[{', '.join(items)}]" if items else "CAST([] AS VARCHAR[])"


def _code(code: str, field: str) -> str:
    return quote_text(f"{code}:{field}")


def _hash_column(entity: str) -> str:
    return quote_ident(f"__dcs_h_{entity}")


def _link_columns(field: str) -> tuple[str, str]:
    """A linked field's columns: the source key it names, and the hash its ID is made of."""
    return quote_ident(f"__dcs_k_{field}"), quote_ident(f"__dcs_l_{field}")


def _allowed(spec: CbmField, entity: EntityDef, name: str, v: str) -> str | None:
    """A predicate the value must meet to fit its core column, or None."""
    if spec.type is FieldType.ENUM:
        return f"{v} IN ({', '.join(quote_text(x) for x in entity.field(name).values)})"
    if spec.type in CODES:
        return f"regexp_full_match({v}, {quote_text(CODES[spec.type])})"
    if spec.type is FieldType.DECIMAL and spec.precision is not None:
        return f"abs({v}) < CAST('1e{spec.precision - (spec.scale or 0)}' AS DOUBLE)"
    return None


class _Compiler:
    def __init__(
        self,
        columns: Sequence[str],
        keys: tuple[str, str, str],
        entities: Mapping[str, EntityDef],
        unpivot: _Unpivot | None = None,
        lookups: Mapping[str, Sequence[str]] | None = None,
        parents: Mapping[str, ParentSpec] | None = None,
        trial: bool = False,
    ) -> None:
        self.columns = {c: DslType.TEXT for c in columns if not c.startswith(RESERVED_PREFIX)}
        self.keys = keys  # tenant, source, stream
        self.protect_keys = False  # the shared source key becomes a pseudonym, and the IDs are keyed
        self.entities = entities
        self.unpivot = unpivot
        self.lookups = lookups or {}  # alias -> the dataset's columns
        self.relations: dict[str, Lookup] = {}  # the lookup tables the plans read
        self.problems: list[str] = []
        self.absent: tuple[str, ...] = ()  # columns a sparse spec reads that the Bronze lacks: null
        self.parents = dict(parents or {})  # what the streams its links name make, by stream
        self.trial = trial
        self.broken: list[str] = []

    def parse(self, where: str, text: str) -> Expr | None:
        try:
            return parse(text)
        except DslError as exc:
            self.problems.append(f"{where}: {exc}")
            return None

    def sql(self, where: str, node: Expr, params: Params, target: DslType) -> str:
        try:
            return to_sql(check(node, self.columns, target, self.lookups), DUCKDB, params, target)
        except DslError as exc:
            self.problems.append(f"{where}: {exc}")
            return "NULL"

    def value(self, f: _Field, params: Params) -> _Value | None:
        kind = for_field(f.spec.type)
        ref = f.ref
        if ref is None:
            return _Value(
                StagedField(f.name, kind, f.protect),
                self.sql(f.where, f.expr, params, kind),
                tuple(sorted(set(values_in(f.expr)))),
            )
        if f.spec.type is not FieldType.REF or f.spec.ref != ref.entity:
            self.problems.append(f"{f.where}: {unparse(f.expr)} does not fit this field")
        elif ref.stream is not None and ref.key is not None:
            return self.linked(f, ref.entity, ref.stream, ref.key, params)
        elif ref.entity not in self.entities:
            self.problems.append(f"{f.where}: ref({ref.entity}): this spec creates no {ref.entity}")
        else:
            return _Value(StagedField(f.name, kind), uuid_sql(_hash_column(ref.entity)), ())
        return None

    def linked(self, f: _Field, entity: str, stream: str, key: Expr, params: Params) -> _Value | None:
        """A field that refers to the record another row makes, of ``stream`` or of this one (ADR-0193)."""
        used = tuple(sorted(set(columns_in(key))))
        if not used:
            self.problems.append(f"{f.where}: the key of its ref_of reads no column")
            return None
        own = stream == self.keys[2]
        keyed = self.protect_keys if own else entity in PSEUDONYMOUS
        parent = self.parents.get(stream)
        staged = StagedField(f.name, DslType.UUID)
        if parent is not None and not parent.makes(entity, key, keyed):
            why = f"the mapping of {stream} makes no {entity} with a key like this one"
            if self.trial or own:
                self.problems.append(f"{f.where}: {why}")
                return None
            self.broken.append(f.where)
            return _Value(staged, "CAST(NULL AS UUID)", used, refers=True)
        whole = " AND ".join(f"{_col(c)} IS NOT NULL" for c in used)
        sql = f"CASE WHEN {whole} THEN {self.sql(f.where, key, params, DslType.TEXT)} END"
        link = _Link(entity, params.add(stream, DslType.TEXT), sql, keyed)
        return _Value(staged, uuid_sql(_link_columns(f.name)[1]), used, link, refers=True)

    def plan(
        self,
        entity: EntityDef,
        fields: Sequence[_Field],
        attributes: Sequence[tuple[str, Expr]],
        kept: Sequence[str],
        pk: Expr,
        filters: Sequence[Expr],
        child: bool,
    ) -> EntityPlan:
        params = Params()
        exclude = [
            self.sql(f"/row_filters/{i}/exclude", f, params, DslType.BOOL) for i, f in enumerate(filters)
        ]
        pk_sql = self.sql("/source_pk", pk, params, DslType.TEXT)
        values = [v for v in (self.value(f, params) for f in fields) if v is not None]
        refs = {f.ref.entity for f in fields if f.ref is not None and f.ref.stream is None}
        made = sorted({entity.table} | (refs & set(self.entities)))
        links = {v.field.name: v.link for v in values if v.link is not None}
        prefix = f"/child_mappings/{entity.table}" if child else ""
        attr_sql = [
            self.sql(f"{prefix}/fields/{ATTRIBUTE}{k}", e, params, DslType.TEXT) for k, e in attributes
        ]
        attr_sql += [_col(c) for c in kept]
        self.relations.update(params.relations)
        rows, order = self.rows(params)
        tenant, source, stream = (params.add(v, DslType.TEXT) for v in self.keys)
        files = len(params.values) + 1
        identity = f"CAST(${files + 1} AS VARCHAR)"
        key = keyed_sql(identity, PK) if self.protect_keys else PK
        hashes = ", ".join(
            f"{hash_sql(tenant, quote_text(e), source, stream, key)} AS {_hash_column(e)}" for e in made
        )
        named = ""
        for name, link in links.items():
            k, h = _link_columns(name)
            named += f", {link.key} AS {k}"
            other = keyed_sql(identity, k) if link.keyed else k
            hashes += f", {hash_sql(tenant, quote_text(link.entity), source, link.stream, other)} AS {h}"
        cols = [f"{v.sql} AS {quote_ident(v.field.stage)}" for v in values]
        cols += [
            f"({' OR '.join(f'{_col(c)} IS NOT NULL' for c in v.used)}) AS {quote_ident('p_' + v.field.name)}"
            for v in values
            if v.used
        ]
        cols += [
            f"nullif(concat_ws(' | ', {', '.join(_col(c) for c in v.used)}), '') AS {quote_ident('r_' + v.field.name)}"
            for v in values
            if v.used
        ]
        cols.append(f"{_list(attr_sql)} AS attr_values")

        reasons = [
            f"CASE WHEN {PK} IS NULL THEN 'missing_key' END",
            f"CASE WHEN {PK} IS NOT NULL AND {DUP} > 1 THEN 'duplicate_key' END",
        ]
        specs = {f.name: f.spec for f in fields}
        for v in values:
            name, val = v.field.name, quote_ident(v.field.stage)
            parsed = v.field.type in PARSED and bool(v.used)
            present = quote_ident("p_" + name)
            if parsed:
                reasons.append(f"CASE WHEN {val} IS NULL AND {present} THEN {_code('unreadable', name)} END")
            allowed = _allowed(specs[name], entity, name, val)
            if allowed is not None:
                code = "out_of_range" if specs[name].type is FieldType.DECIMAL else "not_allowed"
                reasons.append(
                    f"CASE WHEN {val} IS NOT NULL AND NOT ({allowed}) THEN {_code(code, name)} END"
                )
            if specs[name].required:
                unread = f" AND NOT {present}" if parsed else ""
                reasons.append(f"CASE WHEN {val} IS NULL{unread} THEN {_code('required', name)} END")

        hidden = entity.table in PSEUDONYMOUS
        shown = [
            "CAST(NULL AS VARCHAR)"
            if hidden or v.field.protect or (v.link is not None and v.link.keyed)
            else f"coalesce(CAST({quote_ident(v.field.stage)} AS VARCHAR), {quote_ident('r_' + v.field.name)})"
            if v.used
            else f"CAST({quote_ident(v.field.stage)} AS VARCHAR)"
            for v in values
        ]
        own = [f"{quote_ident(v.field.stage)} IS NOT NULL" for v in values if v.used and not v.refers]
        if attr_sql:
            own.append("len(list_filter(attr_values, lambda x: x IS NOT NULL)) > 0")
        own = own or [f"{quote_ident('p_' + v.field.name)}" for v in values if v.refers]
        where = f"\nWHERE {' OR '.join(own)}" if child and own else ""
        stage = "".join(f", {quote_ident(v.field.stage)}" for v in values)
        latest = ", ".join(f"{c} DESC" for c in order)
        dup = f"row_number() OVER (PARTITION BY {PK} ORDER BY {latest}) AS {DUP}"
        dropped = " OR ".join(f"coalesce({e}, false)" for e in exclude)
        read = "".join(f"{name} AS ({body}),\n" for name, body in rows)
        last = rows[-1][0] if rows else "src"
        if params.lookups:
            read += f"looked AS ({with_lookups(params, last)}),\n"
            last = "looked"
        sql = (
            f"WITH src AS (SELECT *{''.join(f', CAST(NULL AS VARCHAR) AS {quote_ident(a)}' for a in self.absent)}"
            f" FROM read_parquet(${files})),\n{read}"
            f"kept AS (SELECT * FROM {last}{f' WHERE NOT ({dropped})' if dropped else ''}),\n"
            f"keyed AS (SELECT *, {pk_sql} AS {PK}{named} FROM kept),\n"
            f"hashed AS (SELECT *, {hashes}, {dup} FROM keyed),\n"
            f"valued AS (SELECT *, {', '.join(cols)} FROM hashed),\n"
            f"checked AS (SELECT *, list_filter({_list(reasons)}, lambda x: x IS NOT NULL) AS reasons FROM valued)\n"
            f"SELECT {uuid_sql(_hash_column(entity.table))} AS id, {PK} AS source_pk,"
            f" CAST({quote_ident(ROW_NUMBER)} AS BIGINT) AS row_no, CAST({quote_ident(LOCATOR)} AS VARCHAR) AS locator,"
            f" reasons, CASE WHEN len(reasons) > 0 THEN {_list(shown)} END AS shown, attr_values{stage}\n"
            f"FROM checked{where}\nORDER BY {', '.join(['row_no', *order[1:]])}"
        )
        keys = tuple(k for k, _ in attributes) + tuple(kept)
        return EntityPlan(
            entity,
            tuple(v.field for v in values),
            keys,
            sql,
            tuple(params.values),
            keyed=self.protect_keys or any(link.keyed for link in links.values()),
            protect_key=self.protect_keys,
            protect_attributes=hidden,
        )

    def rows(self, params: Params) -> tuple[list[tuple[str, str]], list[str]]:
        """The CTEs that turn ``src`` into the rows the expressions read (none without an unpivot), and the columns
        that order them as the source does."""
        order = [quote_ident(ROW_NUMBER)]
        u = self.unpivot
        if u is None:
            return [], order
        headers = ", ".join(params.add(c, DslType.TEXT) for c in u.columns)
        cells = ", ".join(quote_ident(c) for c in u.columns)
        name, value, position, locator = (quote_ident(c) for c in (u.name, u.value, POSITION, LOCATOR))
        turned = (
            f"SELECT * EXCLUDE ({cells}), unnest([{headers}]) AS {name}, unnest([{cells}]) AS {value}, "
            f"unnest(range(1, {len(u.columns) + 1})) AS {position} FROM src"
        )
        unpivoted = (
            f"SELECT * REPLACE (concat({locator}, ',column=', CAST(to_json({name}) AS VARCHAR)) AS {locator}) "
            f"FROM turned WHERE {DUCKDB.fn('col')}({value}) IS NOT NULL"
        )
        return [("turned", turned), ("unpivoted", unpivoted)], [*order, position]


def _field_spec(entity: EntityDef, name: str) -> CbmField:
    if name in MAPPABLE_COMMON:
        return MAPPABLE_COMMON[name]
    return entity.field(name).spec


def _protection(entity: str, spec: CbmField) -> Protect | None:
    if spec.type is FieldType.SECRET:
        return Protect.SECRET
    if entity in PSEUDONYMOUS and spec.pii is not Pii.NONE:
        return Protect.PSEUDONYM
    return None


def _clear_reads(
    parsed: Mapping[str, tuple[list[_Field], list[tuple[str, Expr]]]], prefixes: Mapping[str, str]
) -> tuple[set[str], list[str]]:
    """The columns secret fields read, and the fields that would store one of them in clear."""
    secret = {
        c
        for fields, _ in parsed.values()
        for f in fields
        if f.protect is Protect.SECRET
        for c in columns_in(f.expr)
    }
    problems: list[str] = []
    for n, (fields, attributes) in parsed.items():
        reads = [(f.where, f.expr) for f in fields if f.protect is not Protect.SECRET]
        reads += [(f"{prefixes[n]}/fields/{ATTRIBUTE}{k}", e) for k, e in attributes]
        for where, expr in reads:
            for c in sorted(secret & set(columns_in(expr))):
                problems.append(
                    f"{where}: reads {c!r}, which a secret field reads: it would be stored in clear"
                )
    return secret, problems


def _reserved(name: str) -> bool:
    return name.casefold().startswith(RESERVED_PREFIX)


def _unpivot(
    item: Mapping[str, Any] | None, columns: list[str]
) -> tuple[_Unpivot | None, list[str], list[str]]:
    """The unpivot, the columns of the rows it makes, and what does not fit this dataset."""
    if item is None:
        return None, columns, []
    u = _Unpivot(tuple(item["columns"]), item["name"], item["value"])
    have = set(columns)
    problems = [
        f"/unpivot/columns/{i}: no such column in this dataset"
        for i, c in enumerate(u.columns)
        if c not in have
    ]
    turned = set(u.columns)
    rest = [c for c in columns if c not in turned]
    taken = {c.casefold() for c in rest}
    for key in ("name", "value"):
        if _reserved(item[key]):
            problems.append(f"/unpivot/{key}: names starting with {RESERVED_PREFIX} are reserved")
        elif item[key].casefold() in taken:
            problems.append(f"/unpivot/{key}: the dataset has a column of this name")
    return u, [*rest, u.name, u.value], problems


def _lookup_columns(
    declared: Mapping[str, Any], datasets: Mapping[str, Sequence[str]]
) -> tuple[dict[str, list[str]], list[str]]:
    """Each lookup's columns, by alias, and the lookups whose dataset is not there."""
    aliases: dict[str, list[str]] = {}
    problems: list[str] = []
    for alias, item in declared.items():
        found = datasets.get(item["dataset_id"])
        if found is None:
            problems.append(f"/lookups/{alias}/dataset_id: no committed dataset of this tenant")
        else:
            aliases[alias] = [c for c in found if not _reserved(c)]
    return aliases, problems


def compile_spec(
    doc: Mapping[str, Any],
    *,
    columns: Sequence[str],
    entities: Mapping[str, EntityDef],
    dictionary: Mapping[str, Any],
    tenant_id: str,
    source_id: str,
    stream: str,
    trial: bool = False,
    lookups: Mapping[str, Sequence[str]] | None = None,
    sparse: bool = False,
    parents: Mapping[str, ParentSpec] | None = None,
) -> CompiledSpec:
    """Check an accepted spec against its contract, the CBM and the dataset's Bronze columns, and compile it.
    ``trial``: a spec of any status, for a dry run (ADR-0062), which writes nothing. ``lookups``: the Bronze columns
    of the tenant's committed datasets that the spec's lookups name, by dataset ID. ``sparse``: a carried version,
    whose columns the dataset lacks read as null (``absent_columns``). ``parents``: what the live mappings of the
    streams its links name make (``dcs_transform.links``); a stream without one is taken at the link's word."""
    problems = mapping_spec_errors(dict(doc), dict(dictionary))
    if problems:
        raise TransformError(problems)
    if not trial and doc["status"] not in LIVE:
        raise TransformError([f"/status: only an accepted spec loads, this one is {doc['status']}"])
    target = doc["target_entity"]
    names = [target, *doc.get("also_creates", [])]
    missing = [n for n in names if n not in entities]
    if missing:
        raise TransformError([f"{n}: not an entity of this CBM version" for n in missing])
    chosen = {n: entities[n] for n in names}
    absent = absent_columns(doc, columns) if sparse else []
    unpivot, rows, problems = _unpivot(
        doc.get("unpivot"), [x for x in [*columns, *absent] if not _reserved(x)]
    )
    aliases, missing_datasets = _lookup_columns(doc.get("lookups", {}), lookups or {})
    problems += missing_datasets
    c = _Compiler(rows, (tenant_id, source_id, stream), chosen, unpivot, aliases, parents, trial)
    c.absent = tuple(absent)
    pk = c.parse("/source_pk", doc["source_pk"])
    if unpivot is not None and pk is not None and unpivot.name not in set(columns_in(pk)):
        problems.append(
            "/source_pk: reads no unpivot name column, so the rows made from one source row share a key"
        )
    filters = [
        c.parse(f"/row_filters/{i}/exclude", f["exclude"]) for i, f in enumerate(doc.get("row_filters", []))
    ]

    versions = list(VERSIONS)
    with_links = versions.index(doc["mapping_spec_version"]) >= versions.index(WITH_LINKS)
    used: set[str] = set()
    for node in (pk, *filters):
        if node is not None:
            used.update(columns_in(node))
    parsed: dict[str, tuple[list[_Field], list[tuple[str, Expr]]]] = {}
    prefixes = {n: "" if n == target else f"/child_mappings/{n}" for n in names}
    for n in names:
        prefix = prefixes[n]
        mapping = doc["fields"] if n == target else doc["child_mappings"][n]["fields"]
        fields: list[_Field] = []
        attributes: list[tuple[str, Expr]] = []
        for name, item in mapping.items():
            where = f"{prefix}/fields/{name}"
            node = c.parse(where, item["expr"])
            if node is None:
                continue
            if name.startswith(ATTRIBUTE):
                used.update(columns_in(node))
                attributes.append((name[len(ATTRIBUTE) :], node))
                continue
            try:
                ref = reference(node)
            except DslError as exc:
                problems.append(f"{where}: {exc}")
                continue
            if ref is not None and ref.stream is not None and not with_links:
                problems.append(f"{where}: ref_of needs mapping_spec_version {WITH_LINKS}")
            if ref is None or ref.stream is None or ref.entity in PSEUDONYMOUS:
                used.update(columns_in(node))  # another link's columns stay with the target's attributes
            spec = _field_spec(chosen[n], name)
            fields.append(_Field(name, spec, node, where, _protection(n, spec), ref))
        parsed[n] = (fields, attributes)
    secret, clear = _clear_reads(parsed, prefixes)
    problems += clear
    if problems or c.problems or pk is None or None in filters:
        raise TransformError(_unique(problems + c.problems))
    c.protect_keys = keyed_ids(names, secret, pk)
    c.parents[stream] = ParentSpec(frozenset(names), key_shape(pk), c.protect_keys)

    kept = [x for x in c.columns if x not in used and x not in c.absent]
    valid = [f for f in filters if f is not None]
    plans = [
        c.plan(chosen[n], *parsed[n], [] if n != target else kept, pk, valid, n != target) for n in names
    ]
    if c.problems:
        raise TransformError(_unique(c.problems))
    tables = tuple(
        LookupPlan(
            relation, doc["lookups"][lk.alias]["dataset_id"], lookup_table(DUCKDB, "read_parquet($1)", lk)
        )
        for relation, lk in sorted(c.relations.items())
    )
    return CompiledSpec(tuple(plans), tables, tuple(_unique(c.broken)))


def keyed_ids(names: Iterable[str], secret: set[str], pk: Expr) -> bool:
    """Whether a spec's IDs are made from a keyed source key (§8.6): it creates a pseudonymous entity, or its key reads
    a column that a secret field reads (``secret``)."""
    return bool(secret & set(columns_in(pk))) or any(n in PSEUDONYMOUS for n in names)


def _unique(items: list[str]) -> list[str]:
    return list(dict.fromkeys(items))


def expressions(doc: Mapping[str, Any]) -> Iterator[str]:
    """A valid spec's expressions: the source key, the row filters and every field of every entity it writes."""
    yield doc["source_pk"]
    for item in doc.get("row_filters", []):
        yield item["exclude"]
    for item in doc["fields"].values():
        yield item["expr"]
    for mapping in doc.get("child_mappings", {}).values():
        for item in mapping["fields"].values():
            yield item["expr"]


def made_columns(doc: Mapping[str, Any]) -> set[str]:
    """The columns a spec's unpivot makes (its name and value): read by its expressions, never in its Bronze."""
    unpivot = doc.get("unpivot") or {}
    return {unpivot[k] for k in ("name", "value") if isinstance(unpivot.get(k), str)}


def absent_columns(doc: Mapping[str, Any], columns: Sequence[str]) -> list[str]:
    """The columns a valid spec reads that are not among ``columns``, in the order it reads them first. An
    expression that does not parse is left out: ``compile_spec`` says what is wrong with it."""
    have = set(columns) | made_columns(doc)
    found: dict[str, None] = {}
    for text in expressions(doc):
        try:
            node = parse(text)
        except DslError:
            continue
        found.update((name, None) for name in columns_in(node) if name not in have and not _reserved(name))
    return list(found)

"""How a table of Snowflake's is read (``reading.OpenTable``), and what a database says it holds.

A table is read by one statement a sync, whose answer Snowflake keeps for a day: a page asked for alone would sort the
table again. One a sync reads to its end is read in no order, which spares its owner the sort; a larger one, or one
whose size nobody knows (a view), in its key's order, so that the next sync can go on with it."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import Column, MetaData, Select, Table, and_, or_, select

from dcs_connector_sdk.rest import ConnectorError
from dcs_connector_sdk.sql import statements
from dcs_connector_sdk.sql.reading import Chunk, Cursor, PageSize, Position
from dcs_connector_sdk.sql.values import Scalar
from dcs_connector_sdk.sql.warehouse import documented
from dcs_connector_sdk.types import ForeignKeyInfo, StreamSelection
from dcs_connector_snowflake.client import Client, Row
from dcs_connector_snowflake.values import COMPARED, Field, Typed, cell, place

SCHEMA = "INFORMATION_SCHEMA"
VIEWS = ("VIEW", "MATERIALIZED VIEW")
TEMPORARY = "TEMPORARY TABLE"  # another session's, which nobody else sees
# What changes without Snowflake saying that the table did: its documentation promises it of a plain table alone
OTHERWISE = ("IS_DYNAMIC", "IS_HYBRID", "IS_ICEBERG")
PRIMARY_KEYS = (
    "SHOW PRIMARY KEYS IN DATABASE"  # the statement's own: no view of INFORMATION_SCHEMA names their columns
)
FOREIGN_KEYS = "SHOW IMPORTED KEYS IN DATABASE"
AGAIN: Position = (
    None,
)  # rows in no order are not gone on with at the next sync: from the first (no key is null)

Place = tuple[str, str]  # a schema and a table


def _view(name: str, texts: Sequence[str], **others: Typed) -> Table:
    columns = [*(Column(n, Typed("TEXT")) for n in texts), *(Column(n, t) for n, t in others.items())]
    return Table(name, MetaData(), *columns, schema=SCHEMA)


TABLES = _view(
    "TABLES",
    ("TABLE_SCHEMA", "TABLE_NAME", "TABLE_TYPE", *OTHERWISE),
    ROW_COUNT=Typed("NUMBER"),
    LAST_ALTERED=Typed("TIMESTAMP_LTZ"),
)
COLUMNS = _view(
    "COLUMNS",
    ("TABLE_SCHEMA", "TABLE_NAME", "COLUMN_NAME", "DATA_TYPE", "IS_NULLABLE"),
    ORDINAL_POSITION=Typed("NUMBER"),
    NUMERIC_PRECISION=Typed("NUMBER"),
    NUMERIC_SCALE=Typed("NUMBER"),
)


@dataclass(frozen=True)
class Found:
    """A table, as Snowflake lists it."""

    schema: str
    name: str
    type: str
    rows: int | None
    mark: str | None  # when it last changed; None: nobody says
    enforced: bool  # whether Snowflake holds its rows to its key: a hybrid table's alone

    @property
    def place(self) -> Place:
        return self.schema, self.name


# ---------------------------------------------------------------------------------------------------- what there is
def _asked(client: Client, statement: Select[Any]) -> Iterator[dict[str, Any]]:
    """The rows of a view of INFORMATION_SCHEMA's by its columns' names."""
    names = [column.name for column in statement.selected_columns]
    for answer in client.query(statement):
        yield from (dict(zip(names, row, strict=True)) for row in answer.rows)


def visible(client: Client) -> bool:
    """Whether the sign-in reaches the database, runs a statement in its warehouse and may see a table."""
    query = select(TABLES.c.TABLE_NAME).where(TABLES.c.TABLE_SCHEMA != SCHEMA).limit(1)
    return any(True for _ in _asked(client, query))


def listed(client: Client) -> list[Found]:
    query = select(*TABLES.columns).where(
        TABLES.c.TABLE_SCHEMA != SCHEMA, TABLES.c.TABLE_TYPE != TEMPORARY
    )  # fmt: skip
    found = []
    with documented():
        for row in _asked(client, query.order_by(TABLES.c.TABLE_SCHEMA, TABLES.c.TABLE_NAME)):
            plain = row["TABLE_TYPE"] == "BASE TABLE" and all(row[name] != "YES" for name in OTHERWISE)
            rows = None if row["ROW_COUNT"] is None or row["TABLE_TYPE"] in VIEWS else int(row["ROW_COUNT"])
            found.append(
                Found(
                    str(row["TABLE_SCHEMA"]),
                    str(row["TABLE_NAME"]),
                    str(row["TABLE_TYPE"]),
                    rows,
                    row["LAST_ALTERED"] if plain else None,
                    row["IS_HYBRID"] == "YES",
                )
            )
    return found


def fields_of(client: Client, first: Place, last: Place) -> dict[Place, list[Field]]:
    """The columns of every table from ``first`` to ``last``, in their order."""
    schema, name = COLUMNS.c.TABLE_SCHEMA, COLUMNS.c.TABLE_NAME
    within = (
        or_(schema > first[0], and_(schema == first[0], name >= first[1])),
        or_(schema < last[0], and_(schema == last[0], name <= last[1])),
        schema != SCHEMA,
    )
    query = select(*COLUMNS.columns).where(*within).order_by(schema, name, COLUMNS.c.ORDINAL_POSITION)
    found: dict[Place, list[Field]] = defaultdict(list)
    with documented():
        for row in _asked(client, query):
            precision, scale = row["NUMERIC_PRECISION"], row["NUMERIC_SCALE"]
            number = row["DATA_TYPE"] == "NUMBER"
            found[str(row["TABLE_SCHEMA"]), str(row["TABLE_NAME"])].append(
                Field(
                    str(row["COLUMN_NAME"]),
                    str(row["DATA_TYPE"]),
                    row["IS_NULLABLE"] != "NO",
                    int(precision) if number and precision is not None else None,
                    int(scale) if number and scale is not None else 0,
                )
            )
    return found


def _shown(client: Client, text: str) -> Iterator[dict[str, str]]:
    for answer in client.run(text):
        yield from ({n: str(v) for n, v in zip(answer.names, row, strict=True)} for row in answer.rows)


def primary_keys(client: Client) -> dict[Place, tuple[str, ...]]:
    """The keys their owners declared."""
    found: dict[Place, list[tuple[int, str]]] = defaultdict(list)
    with documented():
        for row in _shown(client, PRIMARY_KEYS):
            place = row["schema_name"], row["table_name"]
            found[place].append((int(row["key_sequence"]), row["column_name"]))
    return {place: tuple(name for _, name in sorted(columns)) for place, columns in found.items()}


def foreign_keys(client: Client) -> dict[Place, tuple[ForeignKeyInfo, ...]]:
    """The links their owners declared: a help to who maps the tables, which a look can do without."""
    found: dict[tuple[Place, Place, str], list[tuple[int, str, str]]] = defaultdict(list)
    try:
        with documented():
            for row in _shown(client, FOREIGN_KEYS):
                here, there = (
                    (row[f"{side}_schema_name"], row[f"{side}_table_name"]) for side in ("fk", "pk")
                )
                pair = int(row["key_sequence"]), row["fk_column_name"], row["pk_column_name"]
                found[here, there, row["fk_name"]].append(pair)
    except ConnectorError:
        return {}
    links: dict[Place, tuple[ForeignKeyInfo, ...]] = {}
    for (here, there, _), pairs in sorted(found.items()):
        _, own, theirs = zip(*sorted(pairs), strict=True)
        links[here] = (*links.get(here, ()), ForeignKeyInfo(own, there[0], there[1], theirs))
    return links


# ------------------------------------------------------------------------------------------------------- one table
class Stored:
    def __init__(
        self,
        client: Client,
        found: Found,
        fields: Sequence[Field],
        declared: tuple[str, ...],
        selection: StreamSelection,
    ) -> None:
        self.client, self.fields = client, list(fields)
        self.mark, self.rows = found.mark, found.rows
        self.places = {f.name: n for n, f in enumerate(self.fields)}
        self.key = selection.key or declared
        self.enforced = found.enforced and not selection.key
        if any(self._field(name).type not in COMPARED for name in self.key):
            raise ConnectorError("invalid_settings")  # nothing is ordered by it
        self.cursor: Cursor | None = None
        if selection.cursor is not None:
            field = self._field(selection.cursor)
            if field.kind is None:
                raise ConnectorError("invalid_settings")
            self.cursor = Cursor(field.name, field.kind, field.python)
        columns = [Column(f.name, Typed(f.type, f.scale)) for f in self.fields]
        self.table = Table(found.name, MetaData(), *columns, schema=found.schema).alias("t")

    def _field(self, name: str) -> Field:
        if name not in self.places:
            raise ConnectorError("invalid_settings")
        return self.fields[self.places[name]]

    def _one(self, statement: Select[Any]) -> str | None:
        """The first cell of the first row; None when there is none."""
        rows = [row for answer in self.client.query(statement) for row in answer.rows]
        return rows[0][0] if rows else None

    def not_a_key(self) -> bool:
        columns: Any = [self.table.columns[name] for name in self.key]
        return self._one(statements.not_a_key(self.table, columns)) is not None

    def high_water(self) -> Scalar:
        assert self.cursor is not None  # noqa: S101 - asked of a table with a cursor
        by: Any = self.table.columns[self.cursor.name]
        with documented():
            raw = self._one(statements.high_water(self.table, by))
            return cell(self._field(self.cursor.name), raw, self.client.limits.max_value_bytes, {})

    # -- its rows ----------------------------------------------------------------------------------------------------

    def snapshot(self, position: Position | None, size: PageSize) -> Iterator[Chunk]:
        most = self.client.limits.max_rows
        if self.rows is None or self.rows > most:
            yield from self._pages(self.key, None if position == AGAIN else position, size)
            return
        statement = statements.select_all(self.table, most + 1)
        yield from (Chunk(rows, AGAIN, last) for rows, last in self._parts(statement, size, most))

    def increment(self, since: Any, position: Position | None, size: PageSize) -> Iterator[Chunk]:
        assert self.cursor is not None  # noqa: S101 - asked of a table with a cursor
        yield from self._pages((self.cursor.name, *self.key), position, size, since)

    def _pages(
        self, order: Sequence[str], position: Position | None, size: PageSize, since: Any = None
    ) -> Iterator[Chunk]:
        most, cap = self.client.limits.max_rows, self.client.limits.max_value_bytes
        by: Any = [self.table.columns[name] for name in order]
        statement = statements.page(
            self.table,
            by,
            most + 1,  # one more than a sync reads says that there are more
            position=position,
            since=None if since is None else (by[0], since),
        )
        for rows, last in self._parts(statement, size, most):
            with documented():
                ends = tuple(place(self._field(n), rows[-1][self.places[n]], cap) for n in order)
            yield Chunk(rows, ends, last)

    def _parts(
        self, statement: Select[Any], size: PageSize, most: int
    ) -> Iterator[tuple[Sequence[Row], bool]]:
        """A statement's rows, as many at a time as the reader asks for; and whether they are the table's last."""
        for answer in self.client.query(statement):
            at = 0
            while at < len(answer.rows):
                rows = answer.rows[at : at + size.rows]
                at += len(rows)
                yield rows, answer.last and at == len(answer.rows) and answer.total <= most

    def whole(self, most: int) -> Iterator[Sequence[Any]]:
        if self.rows is not None and self.rows > most:  # known without reading a row
            raise ConnectorError("table_too_large")
        size = PageSize(self.client.limits.page_rows)
        size.rows = size.most  # Snowflake itself ends a part at some megabytes
        yield from (rows for rows, _ in self._parts(statements.select_all(self.table, most + 1), size, most))

    def records(self, rows: Sequence[Any], counts: dict[str, int]) -> list[dict[str, Any]]:
        cap = self.client.limits.max_value_bytes
        with documented():
            return [
                {f.name: cell(f, raw, cap, counts) for f, raw in zip(self.fields, row, strict=True)}
                for row in rows
            ]


__all__ = [
    "VIEWS",
    "Found",
    "Place",
    "Stored",
    "fields_of",
    "foreign_keys",
    "listed",
    "primary_keys",
    "visible",
]

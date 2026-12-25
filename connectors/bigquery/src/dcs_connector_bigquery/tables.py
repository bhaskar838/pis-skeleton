"""How a table of BigQuery's is read (``reading.OpenTable``).

* ``Stored``: a table is read from its first row to its last as it lies, which costs nothing, and its changes by a
  query. One of more rows than a sync reads is read by queries in its key's order, which it can go on with after the
  table has changed; so is a view, or what lies outside BigQuery.
* ``Days``: tables that come one a day (``events_20261225``: Google Analytics' export, and every loader that shards by
  date) are one stream. Each day is read as it lies; a row is known by its day and its place in it. Google rewrites a
  day for three days after it: every sync reads those again, and never the older ones."""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from typing import Any

from sqlalchemy import Column, ColumnElement, MetaData, Table, column, or_

from dcs_connector_bigquery.client import Answer, Cells, Client
from dcs_connector_bigquery.values import KINDS, PYTHON, Field, Typed, repeated, row, type_of
from dcs_connector_sdk.rest import ConnectorError
from dcs_connector_sdk.sql import statements
from dcs_connector_sdk.sql.nested import keyed
from dcs_connector_sdk.sql.reading import Chunk, Cursor, PageSize, Position, bound
from dcs_connector_sdk.sql.values import Scalar
from dcs_connector_sdk.sql.warehouse import documented
from dcs_connector_sdk.types import StreamSelection

TABLE = "TABLE"
DAY, DAY_ROW = "_day", "_day_row"
SETTLES = timedelta(days=3)
FIRST = {"DATE": date(1, 1, 1), "DATETIME": datetime(1, 1, 1), "TIMESTAMP": datetime(1, 1, 1, tzinfo=UTC)}  # noqa: DTZ001
INGESTED = "_PARTITIONTIME"  # a table partitioned by when its rows arrived has no column that says so
AGAIN: Position = (
    None,
)  # rows as they lie are not gone on with at the next sync: from the first (no key is null)


def declared_key(meta: Mapping[str, Any]) -> tuple[str, ...]:
    """The primary key its owner declared, which BigQuery holds no row to."""
    return tuple(str(c) for c in meta.get("tableConstraints", {}).get("primaryKey", {}).get("columns", ()))


def fields_of(meta: Mapping[str, Any]) -> list[Field]:
    return list(meta.get("schema", {}).get("fields", ()))


class Stored:
    enforced = False  # neither its owner's word for a key nor BigQuery's own binds a row

    def __init__(
        self, client: Client, dataset: str, name: str, meta: Mapping[str, Any], selection: StreamSelection
    ) -> None:
        self.client, self.dataset, self.name, self.meta = client, dataset, name, meta
        self.fields = fields_of(meta)
        types = {str(f["name"]): type_of(f) for f in self.fields}
        self.key = selection.key or declared_key(meta)
        if any(types.get(k) not in PYTHON for k in self.key):  # no such column, or one nothing is ordered by
            raise ConnectorError("invalid_settings")
        self.cursor: Cursor | None = None
        if selection.cursor is not None:
            kind = KINDS.get(types.get(selection.cursor, ""))
            if kind is None:
                raise ConnectorError("invalid_settings")
            self.cursor = Cursor(selection.cursor, kind, PYTHON[types[selection.cursor]])
        self.stored = meta.get("type") == TABLE  # else there is no reading it but by a query
        self.large = self.stored and int(meta.get("numRows") or 0) > client.limits.max_rows
        # Rows still in the streaming buffer move no time stamp
        moving = not self.stored or "streamingBuffer" in meta
        self.mark: str | None = None if moving else str(meta["lastModifiedTime"])
        columns = [Column(n, Typed(t)) for n, t in types.items()]
        self.table = Table(name, MetaData(), *columns, schema=dataset).alias("t")
        self.types = types

    # -- asked of it ---------------------------------------------------------------------------------------------

    def _partitions(self) -> ColumnElement[bool] | None:
        """What a table that refuses a query without its partitions' column is asked with: all of them."""
        if not self.meta.get("requirePartitionFilter"):
            return None
        by: Any = column(INGESTED, Typed("TIMESTAMP"))
        first: Any = FIRST["TIMESTAMP"]
        if by_range := self.meta.get("rangePartitioning"):
            by, first = self.table.columns[str(by_range["field"])], -(2**63)
        elif name := self.meta.get("timePartitioning", {}).get("field"):
            by, first = self.table.columns[str(name)], FIRST[self.types[str(name)]]
        return or_(by >= first, by.is_(None))

    def _query(self, statement: Any, size: PageSize) -> Iterator[Answer]:
        return self.client.query(statement, self.meta.get("location"), size)

    def _one(self, statement: Any) -> Any:
        """The first cell of the first row; None when there is none."""
        if (within := self._partitions()) is not None:
            statement = statement.where(within)
        rows = [cells for page in self._query(statement, PageSize(1)) for cells in page.rows]
        with documented():
            return rows[0]["f"][0]["v"] if rows else None

    def not_a_key(self) -> bool:
        columns: Any = [self.table.columns[k] for k in self.key]
        return self._one(statements.not_a_key(self.table, columns)) is not None

    def high_water(self) -> Scalar:
        assert self.cursor is not None  # noqa: S101 - asked of a table with a cursor
        name = self.cursor.name
        by: Any = self.table.columns[name]
        try:
            found = self._one(statements.high_water(self.table, by))
        except ConnectorError as exc:
            if exc.reason != "cost_limit":
                raise
            return None  # no changes to be read next time: whole again
        field = next(f for f in self.fields if f["name"] == name)
        with documented():
            value: Scalar = row([field], {"f": [{"v": found}]}, self.client.limits.max_value_bytes, {})[name]
        return value

    # -- its rows ----------------------------------------------------------------------------------------------------

    def snapshot(self, position: Position | None, size: PageSize) -> Iterator[Chunk]:
        if not self.stored or self.large:
            yield from self._pages(self.key, None if position == AGAIN else position, size)
            return
        at = 0
        while True:
            page = self.client.rows(self.dataset, self.name, at, size.rows)
            at += len(page.rows)
            if page.rows:
                yield Chunk(page.rows, AGAIN, page.last)
            if page.last:
                return

    def increment(self, since: Any, position: Position | None, size: PageSize) -> Iterator[Chunk]:
        assert self.cursor is not None  # noqa: S101 - asked of a table with a cursor
        yield from self._pages((self.cursor.name, *self.key), position, size, since)

    def _pages(
        self, order: Sequence[str], position: Position | None, size: PageSize, since: Any = None
    ) -> Iterator[Chunk]:
        """One query, a page of its answer at a time: every page asked for alone would scan the table again."""
        most = self.client.limits.max_rows
        by: Any = [self.table.columns[name] for name in order]
        after = None
        if position is not None:
            after = [bound(v, PYTHON[self.types[n]]) for v, n in zip(position, order, strict=True)]
        statement = statements.page(
            self.table,
            by,
            most + 1,  # one more than a sync reads says that there are more
            position=after,
            since=None if since is None else (by[0], since),
            below=self._partitions(),
        )
        for page in self._query(statement, size):
            if page.rows:
                ends = self._records(page.rows[-1:], {})[0]
                last = page.last and page.total <= most
                yield Chunk(page.rows, tuple(ends[name] for name in order), last)

    def whole(self, most: int) -> Iterator[Sequence[Any]]:
        if self.large:  # known without reading a row
            raise ConnectorError("table_too_large")
        size = PageSize(self.client.limits.page_rows)
        size.rows = size.most  # BigQuery itself ends a page at some megabytes
        if not self.stored:
            statement = statements.select_all(self.table, most + 1)
            if (within := self._partitions()) is not None:
                statement = statement.where(within)
            yield from (page.rows for page in self._query(statement, size))
            return
        at = 0
        while at <= most:
            page = self.client.rows(self.dataset, self.name, at, min(size.rows, most + 1 - at))
            at += len(page.rows)
            if page.rows:
                yield page.rows
            if page.last:
                return

    def _records(self, rows: Sequence[Cells], counts: dict[str, int]) -> list[dict[str, Any]]:
        with documented():
            return [row(self.fields, r, self.client.limits.max_value_bytes, counts) for r in rows]

    def records(self, rows: Sequence[Any], counts: dict[str, int]) -> list[dict[str, Any]]:
        found = self._records(rows, counts)
        nested = any(repeated(f) or "fields" in f for f in self.fields)
        return [keyed(r, self.key) for r in found] if self.key and nested else found


class Days:
    key = (DAY, DAY_ROW)
    enforced = True  # DCS makes it
    mark: str | None = None
    cursor = Cursor(DAY, "datetime", date, settles=SETTLES)

    def __init__(self, client: Client, dataset: str, prefix: str, days: Sequence[date]) -> None:
        self.client, self.dataset, self.prefix, self.days = client, dataset, prefix, sorted(days)

    def not_a_key(self) -> bool:
        return False

    def high_water(self) -> Scalar:
        return self.days[-1].isoformat()

    def snapshot(self, position: Position | None, size: PageSize) -> Iterator[Chunk]:
        yield from self._from(self.days[0], position, size)

    def increment(self, since: Any, position: Position | None, size: PageSize) -> Iterator[Chunk]:
        """``position`` is a day and a place in it here too: the cursor's value comes first of a cursor and a key, and
        the key says the day again."""
        yield from self._from(since, position, size, cursor=True)

    def _from(
        self, since: date, position: Position | None, size: PageSize, cursor: bool = False
    ) -> Iterator[Chunk]:
        at = 0
        if position is not None:
            since, at = date.fromisoformat(str(position[0])), int(position[-1] or 0)
        days = [d for d in self.days if d >= since]
        for day in days:
            if day != since:
                at = 0
            name = f"{self.prefix}{day:%Y%m%d}"
            fields = fields_of(self.client.table(self.dataset, name))  # a day has columns of its own
            while True:
                page = self.client.rows(self.dataset, name, at, size.rows)
                rows = [(day, at + n, fields, cells) for n, cells in enumerate(page.rows)]
                at += len(rows)
                if rows:
                    place = (day.isoformat(), at)
                    yield Chunk(rows, (place[0], *place) if cursor else place, page.last and day == days[-1])
                if page.last:
                    break

    def whole(self, most: int) -> Iterator[Sequence[Any]]:
        raise NotImplementedError  # it has a key

    def records(self, rows: Sequence[Any], counts: dict[str, int]) -> list[dict[str, Any]]:
        cap = self.client.limits.max_value_bytes
        with documented():
            return [
                keyed({DAY: day.isoformat(), DAY_ROW: n, **row(fields, cells, cap, counts)}, self.key)
                for day, n, fields, cells in rows
            ]


__all__ = ["DAY", "DAY_ROW", "TABLE", "Days", "Stored", "declared_key", "fields_of"]

"""The only statements a database connector sends (ADR-0152 §3, §6): ``SELECT``, built by SQLAlchemy Core from a table
reflection found, never from text.

* ``page``: one keyset page. ``order`` is the key (a snapshot) or the cursor then the key (an increment); ``after``
  the values of the last row read, written out as ``k1 > v1 OR (k1 = v1 AND k2 > v2) ...``, which every engine reads
  alike (row-value comparison is not portable); ``since`` the cursor's start, inclusive; ``below`` an engine's upper
  bound (what SQL Server's ``MIN_ACTIVE_ROWVERSION()`` was just before).
* ``high_water``: the cursor's highest value, when a snapshot starts, under the same bound.
* ``not_a_key``: a row when the columns an owner named as a table's key are empty or repeated in some rows;
* ``select_all``: a table with no key, read in one streamed statement that ends by itself past the row guard;
* ``probe``: ``SELECT 1``, for a connection check.

Values are bound parameters with the column's type, so a date-time binds as a date-time and a decimal as a decimal.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from sqlalchemy import ColumnElement, FromClause, Select, and_, func, literal, or_, select
from sqlalchemy.sql.elements import ColumnClause


def after(order: Sequence[ColumnElement[Any]], values: Sequence[Any]) -> ColumnElement[bool]:
    """Rows after ``values`` in ``order`` (ascending on every column)."""
    if not order or len(order) != len(values):
        raise ValueError("a position needs a value per ordering column")
    # A bare True or False only compares with ``=`` in SQLAlchemy
    values = [literal(v, c.type) if isinstance(v, bool) else v for v, c in zip(values, order, strict=True)]
    terms = [
        and_(*(c == v for c, v in zip(order[:i], values[:i], strict=True)), order[i] > values[i])
        for i in range(len(order))
    ]
    return or_(*terms)


def page(
    table: FromClause,
    order: Sequence[ColumnElement[Any]],
    limit: int,
    *,
    position: Sequence[Any] | None = None,
    since: tuple[ColumnClause[Any], Any] | None = None,
    below: ColumnElement[bool] | None = None,
) -> Select[Any]:
    if limit < 1:
        raise ValueError("a page holds at least one row")
    query = select(*table.columns).order_by(*(c.asc() for c in order)).limit(limit)
    if since is not None:
        column, start = since
        query = query.where(column >= start)
    if position is not None:
        query = query.where(after(order, position))
    if below is not None:
        query = query.where(below)
    return query


def select_all(table: FromClause, limit: int) -> Select[Any]:
    return select(*table.columns).limit(limit)


def high_water(
    table: FromClause, cursor: ColumnClause[Any], *, below: ColumnElement[bool] | None = None
) -> Select[Any]:
    query = select(func.max(cursor)).select_from(table)
    return query if below is None else query.where(below)


def not_a_key(table: FromClause, key: Sequence[ColumnClause[Any]]) -> Select[Any]:
    """A row when some rows of ``table`` share their ``key`` or lack a value of it (a group of nulls counts none):
    keyset pages would skip such rows, and Bronze could not tell them apart."""
    missing = [func.count(column) == 0 for column in key]
    query = select(literal(1)).select_from(table).group_by(*key)
    return query.having(or_(func.count() > 1, *missing)).limit(1)


def probe() -> Select[Any]:
    return select(literal(1))

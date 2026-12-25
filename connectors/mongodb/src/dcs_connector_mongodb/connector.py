"""MongoDB (P5-T1e, ADR-0172): ``TableConnector`` over PyMongo. A source is one database; its streams are the
collections, time series and views its user may read.

**Connecting.** The driver is given the one address the acquire worker's guard checked and told to stay there
(``directConnection``): it asks no name server, and follows no member the server names. A cluster known by a DNS
service record (MongoDB Atlas) is resolved by the worker, each member checked (``egress.database_reach``). TLS verifies
the name the owner typed, not the address: ``Named`` puts that name, and the source's certificates, into every
connection the driver opens. PyMongo builds a TLS context of its own first, so if a later version stopped reading
ours, a server would be refused, not trusted.

**Only reading.** MongoDB has no read-only session, so this package sends five commands and no other: ``hello``,
``listCollections``, ``listIndexes``, ``count`` and ``find`` (and one fixed ``aggregate``, which looks for a repeated
value of a key the owner named). The contract suite reads as a user that can write and asks the server what was done.

**Reading.** A page is a ``find`` in the key's order, after the last page's last document (``documents.after``), each
within the panel's statement time (``maxTimeMS``). A page ends early when its documents are large. A view's or a time
series' documents have no key the server keeps: read whole, unless the owner names one.

**Reasons** come from the server's error numbers and the driver's error types; messages are never kept or logged.
"""

from __future__ import annotations

import logging
import socket
import ssl
from collections.abc import Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime
from decimal import Decimal
from typing import Any, Final

import bson
from bson.codec_options import CodecOptions
from bson.errors import BSONError
from bson.raw_bson import RawBSONDocument
from pymongo import ASCENDING, DESCENDING, MongoClient
from pymongo.cursor import Cursor as Found
from pymongo.database import Database
from pymongo.errors import (
    ConfigurationError,
    NetworkTimeout,
    OperationFailure,
    PyMongoError,
)

from dcs_connector_mongodb.documents import (
    EXACT,
    VALUES,
    after,
    again,
    columns,
    compares,
    kept,
    number,
    record,
)
from dcs_connector_sdk.rest import ConnectorError
from dcs_connector_sdk.sql.base import TableConnector, Target
from dcs_connector_sdk.sql.discovery import MAX_TABLES, Discovery, candidates
from dcs_connector_sdk.sql.naming import clashing, stream_name
from dcs_connector_sdk.sql.nested import keyed
from dcs_connector_sdk.sql.reading import (
    STREAM_ROWS,
    Chunk,
    Cursor,
    Limits,
    PageSize,
    Position,
)
from dcs_connector_sdk.sql.tls import tls_context
from dcs_connector_sdk.sql.values import Scalar
from dcs_connector_sdk.types import CheckReason, ColumnInfo, ResolvedConfig, StreamDescriptor, StreamSelection

# The driver logs its commands, filters and documents among them, at DEBUG, and its servers at INFO.
logging.getLogger("pymongo").setLevel(logging.WARNING)

KEY: Final = "_id"
GRACE_S: Final = 30  # what the driver waits past the statement timeout before it gives the server up
AT_ONCE: Final = 8  # collections looked at together
PAGE_BYTES: Final = 16 * 1024 * 1024  # of documents held at a time: once read, one takes ten times its bytes
SAMPLE: Final = 50  # documents from each end of a collection, which say what fields it has
SAMPLE_BYTES: Final = 8 * 1024 * 1024
SAMPLE_S: Final = 5  # a view may work for hours before its first document
DISK_BY_DEFAULT: Final = 17  # MongoDB 6.0's wire version: a sort too large for memory goes to disk unasked

SIGN_IN: Final = (11, 18, 8000)  # no such user, a wrong password; Atlas has a number of its own
REASONS: Final[Mapping[int, CheckReason]] = {
    **dict.fromkeys((13, 8000), "forbidden"),
    **dict.fromkeys((11, 18), "unauthorized"),
    26: "not_found",
    **dict.fromkeys((43, 50, 262), "timed_out"),  # a cursor or a statement the server ended
    **dict.fromkeys(
        (6, 7, 89, 91, 189, 10107, 11600, 11602, 13435, 13436), "unreachable"
    ),  # stopping, or no member
}

Raw = RawBSONDocument
Filter = Mapping[str, Any]


class Named:
    """A source's TLS as PyMongo asks for it: the certificate must be for ``host``, whatever address was connected
    to. No session is resumed: a resumed one shows no certificate to compare with a pinned one."""

    check_hostname = True  # done here; the driver would check the address
    verify_mode = ssl.CERT_REQUIRED

    def __init__(self, context: ssl.SSLContext, host: str) -> None:
        self.context, self.host = context, host

    def wrap_socket(
        self, sock: socket.socket, server_hostname: str | None = None, session: Any = None
    ) -> ssl.SSLSocket:
        return self.context.wrap_socket(sock, server_hostname=self.host)


class Session:
    """A signed-in connection to the source's database, and all DCS asks through it."""

    def __init__(self, db: Database[Raw], limits: Limits, wire: int) -> None:
        self.db, self.limits = db, limits
        self.disk = True if wire < DISK_BY_DEFAULT else None

    def _ms(self, most_s: int | None = None) -> int:
        return int(min(self.limits.statement_timeout_s, most_s or self.limits.statement_timeout_s) * 1000)

    def listed(self) -> dict[str, str]:
        """The collections this user may read, and what each is (collection, timeseries, view), without the server's
        own. A user who may read some collections alone is told of those."""
        found = self.db.list_collections(nameOnly=True, authorizedCollections=True, maxTimeMS=self._ms())
        return {str(c["name"]): str(c["type"]) for c in found if not str(c["name"]).startswith("system.")}

    def find(
        self,
        name: str,
        where: Filter,
        *,
        sort: Sequence[tuple[str, int]] = (),
        limit: int,
        most_s: int | None = None,
    ) -> Found[Raw]:
        return self.db[name].find(
            where,
            sort=list(sort) or None,
            limit=limit,
            max_time_ms=self._ms(most_s),
            allow_disk_use=self.disk if sort else None,
        )

    def sample(self, name: str, keyed: bool) -> list[dict[str, Any]]:
        """Some documents, to see what fields they have: the oldest and the newest by ``_id`` where one is kept."""
        ends = ([(KEY, ASCENDING)], [(KEY, DESCENDING)]) if keyed else ([],)
        docs: list[dict[str, Any]] = []
        for sort in ends:
            weight = 0
            with self.find(name, {}, sort=sort, limit=SAMPLE, most_s=SAMPLE_S) as found:
                for doc in found:
                    docs.append(_decoded(doc, VALUES))
                    weight += len(doc.raw)
                    if weight >= SAMPLE_BYTES:
                        break
        return docs

    def estimate(self, name: str) -> int:
        """The server's own count, from the collection's metadata: nothing is counted."""
        return int(self.db[name].estimated_document_count(maxTimeMS=self._ms(SAMPLE_S)))

    def indexed(self, name: str) -> frozenset[str]:
        """The fields an index begins with."""
        found = self.db[name].index_information().values()
        return frozenset(str(index["key"][0][0]) for index in found if index.get("key"))

    def repeats(self, name: str, key: Sequence[str]) -> bool:
        """Whether two documents share ``key``, or one leaves a field of it empty or holds a list there."""
        empty = [{k: None} for k in key] + [{k: {"$type": "array"}} for k in key]  # None: missing, too
        if next(self.find(name, {"$or": empty}, limit=1), None) is not None:
            return True
        same = {str(i): f"${k}" for i, k in enumerate(key)}
        twice = self.db[name].aggregate(
            [{"$group": {KEY: same, "n": {"$sum": 1}}}, {"$match": {"n": {"$gt": 1}}}, {"$limit": 1}],
            allowDiskUse=True,
            maxTimeMS=self._ms(),
        )
        return next(iter(twice), None) is not None


def _decoded(doc: Raw, options: CodecOptions[dict[str, Any]]) -> dict[str, Any]:
    try:
        return bson.decode(doc.raw, options)
    except RecursionError:  # nested past what the server itself takes
        raise BSONError("nested too deep") from None


class Collection:
    """``reading.OpenTable`` over a collection, or over a view or a time series by the key its owner named."""

    mark: str | None = None  # the server does not say when a collection last changed

    def __init__(
        self, session: Session, name: str, key: tuple[str, ...], cursor: Cursor | None, enforced: bool = True
    ) -> None:
        self.session, self.name, self.key, self.cursor = session, name, key, cursor
        self.enforced = enforced

    def not_a_key(self) -> bool:
        return self.session.repeats(self.name, self.key)

    def high_water(self) -> Scalar:
        assert self.cursor is not None  # noqa: S101 - asked of a collection with a cursor
        name = self.cursor.name
        of_its_kind = {name: {"$type": "date" if self.cursor.kind == "datetime" else "number"}}
        found = self.session.find(self.name, of_its_kind, sort=[(name, DESCENDING)], limit=1)
        doc = next(found, None)
        value: Scalar = None if doc is None else self.records([doc], {})[0][name]
        return value

    def snapshot(self, position: Position | None, size: PageSize) -> Iterator[Chunk]:
        yield from self._pages(self.key, position, size)

    def increment(self, since: Any, position: Position | None, size: PageSize) -> Iterator[Chunk]:
        assert self.cursor is not None  # noqa: S101 - asked of a collection with a cursor
        since = number(since) if isinstance(since, Decimal) else since
        yield from self._pages((self.cursor.name, *self.key), position, size, since)

    def _pages(
        self, order: Sequence[str], position: Position | None, size: PageSize, since: Any = None
    ) -> Iterator[Chunk]:
        """Pages in the order of ``order``; with ``since``, of documents whose first field of it is that or later, and
        of its type."""
        at = None if position is None else [again(str(p)) for p in position]
        while True:
            asked, rows, weight = size.rows, [], 0
            with self.session.find(
                self.name, _where(order, at, since), sort=[(name, ASCENDING) for name in order], limit=asked
            ) as found:
                for doc in found:
                    rows.append(doc)
                    weight += len(doc.raw)
                    if weight >= PAGE_BYTES:  # large documents: the next page goes on from here
                        break
            last = len(rows) < asked and weight < PAGE_BYTES
            if rows:
                ends = _decoded(rows[-1], EXACT)
                at = [ends.get(name) for name in order]
                yield Chunk(rows, tuple(kept(v) for v in at), last=last)
            if last:
                return

    def whole(self, most: int) -> Iterator[Sequence[Any]]:
        rows: list[Raw] = []
        weight = 0
        with self.session.find(self.name, {}, limit=most + 1) as found:
            for doc in found:
                rows.append(doc)
                weight += len(doc.raw)
                if len(rows) >= STREAM_ROWS or weight >= PAGE_BYTES:
                    yield rows
                    rows, weight = [], 0
        if rows:
            yield rows

    def records(self, rows: Sequence[Raw], counts: dict[str, int]) -> list[dict[str, Any]]:
        cap = self.session.limits.max_value_bytes
        found = [record(_decoded(row, VALUES), self.key, cap, counts) for row in rows]
        return [keyed(r, self.key) for r in found] if self.key else found


def _where(order: Sequence[str], at: Sequence[Any] | None, since: Any) -> Filter:
    if since is None:
        return {} if at is None else after(order, at)
    cursor = order[0]
    if at is None:
        return {cursor: {"$gte": since}}
    # From where the last page ended: those at the same moment by their key, then every later one
    return {
        "$and": [{cursor: {"$gte": at[0]}}, {"$or": [{cursor: {"$gt": at[0]}}, after(order[1:], at[1:])]}]
    }


class MongoDB(TableConnector):
    id = "mongodb"
    version = "1.0.0"
    PINS_ANY = True
    DEFAULT_PORT = 27017
    SERVICE = "_mongodb._tcp"
    DOCUMENTS = True
    FAILURES = (PyMongoError, BSONError)

    # -- connecting ------------------------------------------------------------------------------------------------

    def _client(self, cfg: ResolvedConfig, target: Target, named: Named | None) -> MongoClient[Raw]:
        connect_ms = int(self.limits.connect_timeout_s * 1000)
        client: MongoClient[Raw] = MongoClient(
            f"[{target.address}]" if ":" in target.address else target.address,
            target.port,
            document_class=RawBSONDocument,
            username=cfg.credentials["user"],
            password=cfg.credentials["password"],
            authSource=cfg.settings.get("auth_database") or "admin",
            directConnection=True,
            connect=False,
            appname="dcs",
            tls=named is not None,
            connectTimeoutMS=connect_ms,
            serverSelectionTimeoutMS=connect_ms,
            socketTimeoutMS=int((self.limits.statement_timeout_s + GRACE_S) * 1000),
            maxPoolSize=AT_ONCE,
            retryWrites=False,
            serverMonitoringMode="poll",
        )
        if named is not None:
            # The slot behind ``_ssl_context``, which no option sets; were it gone, this line would raise
            client.options.pool_options._PoolOptions__ssl_context = named  # type: ignore[attr-defined]
        return client

    def _answers(self, target: Target, named: Named | None) -> None:
        """Whether anyone is there, and is who the owner says: the driver would try again until its time is up, and
        call both the same."""
        try:
            place = (target.address, target.port)
            with socket.create_connection(place, timeout=self.limits.connect_timeout_s) as sock:
                if named is not None:
                    named.wrap_socket(sock).close()
        except ssl.SSLError:
            raise ConnectorError("tls_failed") from None
        except OSError as exc:  # a server without TLS hangs up on it
            spoke = named is not None and isinstance(exc, ConnectionResetError)
            raise ConnectorError("tls_failed" if spoke else "unreachable") from None

    @contextmanager
    def session(self, cfg: ResolvedConfig) -> Iterator[Session]:
        with self.reach(cfg) as target:
            named = None if target.tls.mode == "none" else Named(tls_context(target.tls), target.host)
            self._answers(target, named)
            with self._client(cfg, target, named) as client:
                try:
                    hello = client.admin.command("hello")  # the first command signs in
                except ConfigurationError:  # the driver's word for a server older than it reads
                    raise ConnectorError("version_unsupported") from None
                except NetworkTimeout:
                    raise ConnectorError("unreachable") from None
                except OperationFailure as exc:
                    refused = exc.code in SIGN_IN
                    raise ConnectorError("unauthorized" if refused else self.reason_for(exc)) from None
                yield Session(client[cfg.settings["database"]], self.limits, int(hello["maxWireVersion"]))

    # -- what is there -----------------------------------------------------------------------------------------------

    def probe(self, cfg: ResolvedConfig) -> None:
        with self.session(cfg) as session:
            if not session.listed():  # the server says nothing of a database that is not there
                raise ConnectorError("not_found")

    def find(self, cfg: ResolvedConfig) -> Discovery:
        with self.session(cfg) as session:
            listed = session.listed()
            streams = {name: stream_name(None, name) for name in sorted(listed)}
            clash = clashing(list(streams.values()))
            shown = [name for name, stream in streams.items() if stream not in clash][:MAX_TABLES]
            with ThreadPoolExecutor(AT_ONCE) as pool:
                looked = pool.map(lambda name: self._look(session, name, listed[name], streams[name]), shown)
                found = tuple(looked)
        return Discovery(found, len(listed) - len(found))

    def _look(self, session: Session, name: str, kind: str, stream: str) -> StreamDescriptor:
        keyed = kind == "collection"
        fields: tuple[ColumnInfo, ...] = ()
        rows, cursors = None, ()  # type: tuple[int | None, tuple[str, ...]]
        try:
            fields = columns(session.sample(name, keyed))
            if keyed:
                rows = session.estimate(name)
                cursors = candidates(fields, indexed=session.indexed(name))
        except OperationFailure:  # a view that is broken or slow, a right that is missing: there all the same
            pass
        return StreamDescriptor(
            name=stream,
            title=name,
            primary_key=(KEY,) if keyed else (),
            cursor_field=None,  # the owner's choice, among ``cursor_candidates``
            supports_incremental=bool(cursors),
            estimated_rows=rows,
            table=name,
            kind="view" if kind == "view" else "table",
            columns=fields,
            cursor_candidates=cursors,
        )

    # -- reading -----------------------------------------------------------------------------------------------------

    @contextmanager
    def opened(self, cfg: ResolvedConfig, selection: StreamSelection) -> Iterator[Collection]:
        with self.session(cfg) as session:
            listed = session.listed()
            names = [name for name in listed if stream_name(None, name) == selection.name]
            if len(names) != 1:
                raise ConnectorError("not_found")
            name = names[0]
            chosen = (*selection.key, *([] if selection.cursor is None else [selection.cursor]))
            if any(not c or "." in c or c.startswith("$") for c in chosen):  # no query can name such a field
                raise ConnectorError("invalid_settings")
            key = selection.key or ((KEY,) if listed[name] == "collection" else ())
            cursor = self._cursor(session, name, selection.cursor)
            yield Collection(session, name, key, cursor, enforced=not selection.key)

    def _cursor(self, session: Session, name: str, field: str | None) -> Cursor | None:
        """How ``field`` compares, by the documents that have it. None when none holds a date or a number there yet:
        there is nothing to read changes by, and the collection is read whole."""
        if field is None:
            return None
        some = session.find(name, {field: {"$type": ["date", "number"]}}, limit=SAMPLE)
        seen = [next((c for c in columns([_decoded(doc, VALUES)]) if c.name == field), None) for doc in some]
        kind = compares((column.declared, 1) for column in seen if column is not None)
        if kind is None:
            return None
        return Cursor(field, kind, datetime if kind == "datetime" else Decimal)

    def reason_for(self, exc: PyMongoError | BSONError) -> CheckReason:
        if isinstance(exc, OperationFailure):
            return REASONS.get(exc.code or 0, "vendor_error")
        if isinstance(exc, NetworkTimeout):
            return "timed_out"
        return "vendor_error" if isinstance(exc, BSONError) else "unreachable"


__all__ = ["MongoDB"]

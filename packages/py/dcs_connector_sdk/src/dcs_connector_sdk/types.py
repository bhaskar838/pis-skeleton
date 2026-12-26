"""What a connector takes and gives (SPEC §5.4, ADR-0116).

``read`` yields events in order: a ``RecordBatch`` per page (the records and the page's raw bytes, for landing), a
``StateCheckpoint`` once a stream is read to its end, and ``LogEvent`` lines that carry codes, never values. The
acquire worker writes what it was given, then keeps the checkpoint: a checkpoint is only kept after everything
yielded before it is committed.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from dcs_connector_sdk.state import CursorKind, StreamState
from dcs_contracts.connector_spec import ConnectorSpec

# Why a connection check failed, in the words S-03 shows. Never the vendor's message: it can echo what was sent.
CheckReason = Literal[
    "unauthorized",  # 401: wrong or revoked credentials
    "forbidden",  # 403: signed in, but the account or plan may not read this
    "not_found",  # 404: wrong address or account
    "rate_limited",  # 429 after every retry
    "unreachable",  # no answer: DNS, connection, timeout
    "vendor_error",  # 5xx after every retry, or an answer that is not what the API documents
    "invalid_settings",  # the settings or credentials do not fit the spec
    "blocked_address",  # an address the owner typed is private, link-local or the metadata address
    "file_too_large",  # a picked drive file above the deployment's upload limit (ADR-0147)
    "tls_failed",  # a database's certificate is not trusted, or not the one the owner pinned (ADR-0152)
    "redirected",  # a database's server sends DCS on to another address, which nobody checked (ADR-0185)
    "timed_out",  # a database statement ran past the statement timeout
    "table_too_large",  # a table with no key holds more rows than one sync reads (ADR-0152 §6)
    "key_not_unique",  # the columns the owner named as a table's key are empty or repeated in some rows (ADR-0154)
    "version_unsupported",  # the database's server is older than its driver reads (ADR-0172)
    "cost_limit",  # a warehouse would charge its owner more for it than DCS allows itself (ADR-0173)
    # the SSH server a database is reached through (ADR-0175)
    "ssh_host_key_unconfirmed",  # its owner has not said that its host key is the right one
    "ssh_host_key_changed",  # it shows another host key than the one its owner confirmed
    "ssh_unreachable",  # it does not answer, or not as an SSH server DCS can speak to
    "ssh_refused",  # it does not take DCS's key for this user
    "ssh_forward_refused",  # it lets DCS in, and not through to the database's address
    "ssh_database_unreachable",  # it could not reach the database itself
    "broken_answer",  # what a paired computer sent of a table is not what it says it is (ADR-0178)
]
LogLevel = Literal["info", "warning", "error"]


@dataclass(frozen=True)
class ResolvedConfig:
    """A source's settings and credentials, as the acquire worker hands them to a connector.

    ``credentials`` holds the values of the chosen auth's fields (secret or not) or, for OAuth, the access token;
    only the acquire worker ever builds one (P4-Q7). ``base_url`` replaces the vendor's address for the vendor
    simulator (dev and CI only): it comes from the deployment, never from a tenant.
    """

    settings: Mapping[str, Any]
    auth_type: str
    credentials: Mapping[str, str] = field(repr=False)
    base_url: str | None = None


@dataclass(frozen=True)
class CheckResult:
    ok: bool
    reason: CheckReason | None = None


@dataclass(frozen=True)
class ColumnInfo:
    """A database column as discovery found it (ADR-0152 §5)."""

    name: str
    declared: str  # the type as the engine names it, for people (``numeric(12,2)``)
    nullable: bool
    cursor: CursorKind | None = None  # how a cursor in it compares; None: it cannot be one


@dataclass(frozen=True)
class ForeignKeyInfo:
    columns: tuple[str, ...]
    referred_namespace: str | None  # None: the table's own
    referred_table: str
    referred_columns: tuple[str, ...]


@dataclass(frozen=True)
class StreamDescriptor:
    """A stream: an API's, or a database's table or view (then ``namespace``, ``table``, ``kind``, ``columns``,
    ``foreign_keys`` and ``cursor_candidates``, which the owner confirms one of)."""

    name: str
    title: str
    primary_key: tuple[str, ...]
    cursor_field: str | None
    supports_incremental: bool
    json_schema: Mapping[str, Any] | None = None
    estimated_rows: int | None = None
    namespace: str | None = None
    table: str | None = None
    kind: Literal["table", "view"] | None = None
    columns: tuple[ColumnInfo, ...] = ()
    foreign_keys: tuple[ForeignKeyInfo, ...] = ()
    cursor_candidates: tuple[str, ...] = ()


@dataclass(frozen=True)
class StreamSelection:
    """A stream to read. For a database table, the owner's choices: the ``cursor`` column changes are read by (None:
    read whole every time) and the ``key`` columns that identify a row, for a table or view with no primary key."""

    name: str
    full_refresh: bool = False  # read from the start date again, ignoring the stream's cursor
    cursor: str | None = None
    key: tuple[str, ...] = ()


@dataclass(frozen=True)
class Page:
    """One answer as received, for the landing zone. No URL: a query string may hold a key."""

    stream: str
    sequence: int  # 1, 2, ... within the stream in this sync
    status: int
    content_type: str
    body: bytes = field(repr=False)


@dataclass(frozen=True)
class RecordBatch:
    """A page's records the read keeps (those read before are left out) and where each sat in the page's records
    (``positions``, 0-based, for Bronze's row locators; empty: in order from 0). Fractions are ``Decimal``, so a
    number keeps the text the vendor wrote."""

    stream: str
    records: tuple[Mapping[str, Any], ...]
    page: Page | None
    positions: tuple[int, ...] = ()


@dataclass(frozen=True)
class StateCheckpoint:
    stream: str
    state: StreamState


@dataclass(frozen=True)
class LogEvent:
    level: LogLevel
    code: str
    stream: str | None = None
    count: int | None = None  # how many records the code is about: a count, never a value


Event = RecordBatch | StateCheckpoint | LogEvent


class Connector(Protocol):
    """§5.4's interface. ``read`` takes each selected stream's state (missing: never synced) and yields events."""

    id: str
    version: str

    def spec(self) -> ConnectorSpec: ...

    def check(self, cfg: ResolvedConfig) -> CheckResult: ...

    def discover(self, cfg: ResolvedConfig) -> list[StreamDescriptor]: ...

    def read(
        self, cfg: ResolvedConfig, streams: Sequence[StreamSelection], state: Mapping[str, StreamState]
    ) -> Iterator[Event]: ...

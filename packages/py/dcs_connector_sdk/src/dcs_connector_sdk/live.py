"""A connector against its vendor's real API, for the nightly live job (P4-T11, ADR-0149; SPEC §14.2).

CI never calls a vendor; this does, once a night, for each connector whose account exists: the job passes the account
as ``DCS_LIVE_CONFIG`` (a repository secret holding ``{"auth_type", "settings", "credentials"}``) and runs

    python -m dcs_connector_sdk.live <connector>

which checks the sign-in, then reads each default stream's first page (a drive: each pick's version; a warehouse: some
of its tables, twice), and prints what it found as counts, never a value, a table's name or a credential. Nothing is
kept. A connector without an account is skipped. A database has no vendor to call: its tests run its real engine.
Exit 0 when everything answered as the contract expects, 1 otherwise (2 for a config that cannot be read).
"""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Callable, Mapping, Sequence
from importlib.metadata import entry_points
from typing import Final, TextIO

import requests

from dcs_connector_sdk.drive import DriveConnector
from dcs_connector_sdk.rest import ConnectorError, RestConnector
from dcs_connector_sdk.sql.reading import Limits
from dcs_connector_sdk.sql.warehouse import Warehouse
from dcs_connector_sdk.state import StreamState
from dcs_connector_sdk.types import (
    RecordBatch,
    ResolvedConfig,
    StateCheckpoint,
    StreamDescriptor,
    StreamSelection,
)

ENV = "DCS_LIVE_CONFIG"
TABLES: Final = 3  # of a warehouse
# A warehouse charges for what it is asked: a night costs its account next to nothing
NIGHTLY: Final = Limits(page_rows=100, max_rows=500, max_scan_bytes=1024**3)
Live = type[RestConnector] | type[Warehouse]


def connector_class(name: str) -> Live | None:
    for group in ("dcs.connectors", "dcs.database_connectors"):
        for ep in entry_points(group=group):
            if ep.name == name:
                loaded = ep.load()
                return loaded if issubclass(loaded, RestConnector | Warehouse) else None
    return None


def config_from(raw: str) -> ResolvedConfig:
    doc = json.loads(raw)
    if not isinstance(doc, Mapping):
        raise ValueError("the live config is a JSON object")
    auth, settings, credentials = doc.get("auth_type"), doc.get("settings", {}), doc.get("credentials", {})
    if not isinstance(auth, str) or not isinstance(settings, Mapping) or not isinstance(credentials, Mapping):
        raise ValueError("the live config names auth_type, settings and credentials")
    if not all(isinstance(v, str) for v in credentials.values()):
        raise ValueError("credentials are text")
    return ResolvedConfig(dict(settings), auth, {str(k): str(v) for k, v in credentials.items()})


def first_page(connector: RestConnector, cfg: ResolvedConfig, stream: str) -> int:
    """The records of the stream's first page; the read stops there."""
    for event in connector.read(cfg, [StreamSelection(stream)], {}):
        if isinstance(event, RecordBatch) and event.stream == stream:
            return len(event.records)
    return 0


def check_live(cls: type[RestConnector], cfg: ResolvedConfig, out: TextIO) -> bool:
    connector = cls()
    result = connector.check(cfg)
    out.write(f"check: {'ok' if result.ok else result.reason}\n")
    if not result.ok:
        return False
    ok = True
    if isinstance(connector, DriveConnector):
        for n, pick in enumerate(connector.picks(cfg), 1):
            try:
                found = connector.stat(cfg, pick)
                out.write(f"pick {n}: a version{' and a size' if found.size is not None else ''}\n")
            except ConnectorError as exc:
                out.write(f"pick {n}: {exc.reason}\n")
                ok = False
        return ok
    for stream in (s for s in connector.spec()["streams"] if s["default"]):
        try:
            out.write(
                f"{stream['name']}: {first_page(connector, cfg, stream['name'])} records on the first page\n"
            )
        except ConnectorError as exc:
            out.write(f"{stream['name']}: {exc.reason}\n")
            ok = False
    return ok


def telling(tables: Sequence[StreamDescriptor]) -> list[StreamDescriptor]:
    """The tables that say most about how DCS reads a warehouse: those with a key and a cursor first."""
    return sorted(tables, key=lambda t: not (t.primary_key and t.cursor_candidates))[:TABLES]


def one_sync(
    connector: Warehouse, cfg: ResolvedConfig, table: StreamDescriptor, state: StreamState | None
) -> tuple[int, StreamState | None]:
    chosen = StreamSelection(table.name, cursor=next(iter(table.cursor_candidates), None))
    rows, kept = 0, state
    for event in connector.read(cfg, [chosen], {} if state is None else {table.name: state}):
        if isinstance(event, RecordBatch):
            rows += len(event.records)
        elif isinstance(event, StateCheckpoint):
            kept = event.state
    return rows, kept


def check_warehouse(cls: type[Warehouse], cfg: ResolvedConfig, out: TextIO) -> bool:
    """The sign-in, what discovery finds, and two syncs of some tables: the second asks as every later one does."""
    with requests.Session() as session:
        session.trust_env = False
        connector = cls(session, limits=NIGHTLY)
        result = connector.check(cfg)
        out.write(f"check: {'ok' if result.ok else result.reason}\n")
        if not result.ok:
            return False
        try:
            tables = connector.discover(cfg)
        except ConnectorError as exc:
            out.write(f"discover: {exc.reason}\n")
            return False
        out.write(f"discover: {len(tables)} tables\n")
        ok = True
        for n, table in enumerate(telling(tables), 1):
            try:
                first, state = one_sync(connector, cfg, table, None)
                then, _ = one_sync(connector, cfg, table, state)
                out.write(f"table {n}: {first} records, then {then}\n")
            except ConnectorError as exc:
                out.write(f"table {n}: {exc.reason}\n")
                ok = ok and exc.reason == "table_too_large"  # one without a key, and our own guard
        return ok


def main(
    argv: list[str] | None = None,
    env: Mapping[str, str] | None = None,
    out: TextIO | None = None,
    find: Callable[[str], Live | None] = connector_class,
) -> int:
    args = sys.argv[1:] if argv is None else argv
    environ = os.environ if env is None else env
    stream = out or sys.stdout
    if len(args) != 1:
        stream.write("usage: python -m dcs_connector_sdk.live <connector>\n")
        return 2
    cls = find(args[0])
    if cls is None:
        stream.write(f"{args[0]}: no such connector\n")
        return 2
    raw = environ.get(ENV, "")
    if not raw:
        stream.write(f"{args[0]}: no live account; skipped\n")
        return 0
    try:
        cfg = config_from(raw)
    except (ValueError, json.JSONDecodeError):
        stream.write(f"{args[0]}: the live config cannot be read\n")  # never echo it: it holds credentials
        return 2
    if issubclass(cls, Warehouse):
        return 0 if check_warehouse(cls, cfg, stream) else 1
    return 0 if check_live(cls, cfg, stream) else 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())

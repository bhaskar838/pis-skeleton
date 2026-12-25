"""A database source in the acquire worker (P5-T2a, ADR-0154): the panel's limits a connector reads by, the shorter
ones for a check or a discovery someone waits for, and which of a sync's states say the tables were read whole.

The connector (``dcs_connector_sdk.sql``) opens a read-only session per table to the address the egress guard checked
(``egress.database_reach``); landing, Bronze, checkpoints and the manifest are the ones API sources use. A database
spends no rate budget: a sync reads one table at a time, on one connection. A warehouse (``sql.warehouse``, ADR-0173) is
asked over HTTPS as an API is, behind the same guard and rate, and says what its owner is charged: a sync keeps within
``max_scan_bytes``.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import timedelta

from acquire_worker.connectors import ShippedDatabase
from control_api.config import ConfigRegistry
from dcs_connector_sdk.sql.base import Reach
from dcs_connector_sdk.sql.reading import Limits
from dcs_connector_sdk.state import StreamState

ReachFor = Callable[[ShippedDatabase], Reach]  # tests give a database beside them
CHECK_S = 8  # to connect, and again for the check's one statement: a person waits, the activity ends after 25
CHECK_TUNNEL_S = 6  # before those, to sign in to an SSH server in between
DISCOVER_STATEMENT_S = 60


async def panel_limits(config: ConfigRegistry) -> Limits:
    """The Wheels settings a sync reads tables by (ADR-0011)."""
    return Limits(
        page_rows=await config.get_int("wheels.db_page_rows"),
        max_rows=await config.get_int("wheels.db_max_rows"),
        statement_timeout_s=await config.get_int("wheels.db_statement_timeout_s"),
        lock_timeout_s=await config.get_int("wheels.db_lock_timeout_s"),
        tunnel_timeout_s=await config.get_int("wheels.ssh_connect_timeout_s"),
        lookback=timedelta(minutes=await config.get_int("wheels.db_lookback_minutes")),
        reread=timedelta(days=await config.get_int("wheels.db_reread_days")),
        max_value_bytes=await config.get_int("wheels.db_max_value_kib") * 1024,
        max_scan_bytes=await config.get_int("wheels.warehouse_max_scan_gib") * 1024**3,
    )


def for_check(limits: Limits) -> Limits:
    return replace(
        limits,
        connect_timeout_s=min(CHECK_S, limits.connect_timeout_s),
        tunnel_timeout_s=min(CHECK_TUNNEL_S, limits.tunnel_timeout_s),
        statement_timeout_s=min(CHECK_S, limits.statement_timeout_s),
        lock_timeout_s=min(CHECK_S, limits.lock_timeout_s),
    )


def for_discovery(limits: Limits) -> Limits:
    return replace(limits, statement_timeout_s=min(DISCOVER_STATEMENT_S, limits.statement_timeout_s))


def read_whole(before: Mapping[str, StreamState], after: Mapping[str, StreamState]) -> bool:
    """Whether this sync read every table of ``after`` from its first row to its last: the manifest's window is
    ``full``. A table's state says when a whole read of it last began, so one that began and ended here is new."""

    def whole(name: str, state: StreamState) -> bool:
        earlier = before.get(name)
        return state.mode is None and (earlier is None or earlier.whole_at != state.whole_at)

    return all(whole(name, state) for name, state in after.items())

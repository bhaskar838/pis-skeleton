"""The tool's read-only database engine (SPEC §7.5 step 3, plan D6, ADR-0083).

The runner mints a login for the run that can read ``engine_api_v1`` and nothing else, and hands it over in
``DCS_DB_DSN``. The engine adds what the server would refuse anyway, so a tool learns it early: every transaction is
read-only, names resolve in ``engine_api_v1`` first, and at most two connections are open (the login's limit).

A DSN holds a password: no error here repeats it.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import Engine, create_engine
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import ArgumentError

from dcs_contracts.tool_run_request import DSN_ENV, ENGINE_SCHEMA

DRIVER = "postgresql+psycopg"
POOL_SIZE = 1
MAX_OVERFLOW = 1  # two connections in all: the run's login allows two (plan D6)


def engine_url(dsn: str) -> URL:
    """``dsn`` as a SQLAlchemy URL for psycopg 3. Accepts ``postgresql://``, ``postgres://`` and the URL itself."""
    try:
        url = make_url(dsn)
    except ArgumentError:
        raise ValueError(f"{DSN_ENV}: not a database URL") from None
    if url.drivername not in ("postgresql", "postgres", DRIVER):
        raise ValueError(f"{DSN_ENV}: a postgresql:// URL")
    return url.set(drivername=DRIVER)


def connect_args(application_name: str) -> dict[str, Any]:
    """libpq settings for every connection: read-only transactions, ``engine_api_v1`` on the search path."""
    return {
        "application_name": application_name[:63],
        "options": f"-c search_path={ENGINE_SCHEMA} -c default_transaction_read_only=on",
    }


def read_only_engine(dsn: str, *, application_name: str) -> Engine:
    """An engine on the run's login. It connects on first use, not here."""
    return create_engine(
        engine_url(dsn),
        pool_size=POOL_SIZE,
        max_overflow=MAX_OVERFLOW,
        connect_args=connect_args(application_name),
    )

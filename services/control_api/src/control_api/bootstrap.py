"""Cluster bootstrap + Control DB migrations. Idempotent; run by the ``control-migrate`` one-shot container.

Creates the Control DB roles and database if missing, applies Alembic migrations as the owner role, then loads the
release's connector catalog (``catalog/``, ``DCS_CATALOG_DIR``; ADR-0128):

* ``dcs_control_owner``  owns ``dcs_control``; runs migrations.
* ``dcs_control_app``    control-api + control-worker (NOBYPASSRLS; DML only).
* ``dcs_control_reader`` data-api (SELECT on a few tables; may read only tenant ``_ro`` credentials).
* ``dcs_control_transform`` transform-worker (SELECT on tenant keys, panel values and tenant ``_rw`` credentials
  only, ADR-0047).
* ``dcs_control_mapping`` mapping-worker (what the transform worker reads, plus the org's locale, its LLM consent
  and the ``llm_call`` meter, ADR-0050).
* ``dcs_control_tools``   tool-runner (what the transform worker reads, plus the tool registry and the org's country and
  business profile, ADR-0088).
* ``dcs_control_acquire`` acquire-worker (API sources, their sync state and their own credentials only, ADR-0117).
* ``dcs_control_bridge``  bridge-relay (the Bridge's tables and the panel's values only, ADR-0158).

And one cluster login outside the Control DB, ``dcs_engine_runs`` (ADR-0087): the tool runner makes and drops each
run's own database login with it. CREATEROLE, and every tenant's ``engine_ro`` WITH ADMIN OPTION but neither INHERIT
nor SET, so it reads no tenant data; provisioning grants a new tenant's, and this grants those already there.

Usage: ``python -m control_api.bootstrap`` with ``DCS_TENANT_ADMIN_URL`` and the role passwords in
``DCS_CONTROL_OWNER_PASSWORD`` / ``DCS_CONTROL_APP_PASSWORD`` / ``DCS_CONTROL_READER_PASSWORD`` /
``DCS_CONTROL_TRANSFORM_PASSWORD`` / ``DCS_CONTROL_MAPPING_PASSWORD`` / ``DCS_CONTROL_TOOLS_PASSWORD`` /
``DCS_CONTROL_ACQUIRE_PASSWORD`` / ``DCS_CONTROL_BRIDGE_PASSWORD`` / ``DCS_ENGINE_RUNS_PASSWORD``.
"""

from __future__ import annotations

import asyncio
import os
from importlib import resources
from pathlib import Path
from urllib.parse import quote, urlsplit, urlunsplit

import asyncpg
from alembic import command
from alembic.config import Config

from control_api.catalog import Loaded, catalog_dir, load, read
from control_api.infra.scram import scram_sha256_verifier
from dcs_common.sqlident import ident
from dcs_common.sqlident import literal as sql_literal

CONTROL_DB = "dcs_control"
VECTOR_EXTENSION = "vector"  # pgvector: Mapping Memory (migration 0011)
ROLES = (
    "dcs_control_owner",
    "dcs_control_app",
    "dcs_control_reader",
    "dcs_control_transform",
    "dcs_control_mapping",
    "dcs_control_tools",
    "dcs_control_acquire",
    "dcs_control_bridge",
)
ENGINE_RUNS_ROLE = "dcs_engine_runs"
ENGINE_RO = r"^t_[a-z0-9]{10}_engine_ro$"


def grant_engine_ro_sql(engine_ro: str) -> str:
    """Lets ``dcs_engine_runs`` make run logins in ``engine_ro`` without reading what it reads."""
    return (
        f"GRANT {ident(engine_ro)} TO {ident(ENGINE_RUNS_ROLE)} WITH ADMIN OPTION, INHERIT FALSE, SET FALSE"
    )


def _with_db(
    url: str, db: str, *, user: str | None = None, password: str | None = None, driver: str = ""
) -> str:
    parts = urlsplit(url)
    host = parts.hostname or "localhost"
    port = f":{parts.port}" if parts.port else ""
    u = user or parts.username or "postgres"
    p = password if password is not None else (parts.password or "")
    auth = f"{quote(u)}:{quote(p)}@" if p else f"{quote(u)}@"
    scheme = "postgresql" + (f"+{driver}" if driver else "")
    return urlunsplit((scheme, f"{auth}{host}{port}", f"/{db}", "", ""))


async def ensure_roles_and_db(admin_url: str, passwords: dict[str, str]) -> None:
    conn = await asyncpg.connect(_with_db(admin_url, "postgres"))
    try:
        for role in ROLES:
            pw = passwords[role]
            exists = await conn.fetchval("SELECT 1 FROM pg_roles WHERE rolname = $1", role)
            verb = "ALTER" if exists else "CREATE"
            await conn.execute(
                f"{verb} ROLE {ident(role)} LOGIN NOSUPERUSER NOBYPASSRLS PASSWORD {sql_literal(pw)}"
            )
        if not await conn.fetchval("SELECT 1 FROM pg_database WHERE datname = $1", CONTROL_DB):
            await conn.execute(f"CREATE DATABASE {ident(CONTROL_DB)} OWNER {ident('dcs_control_owner')}")
        await conn.execute(f"REVOKE ALL ON DATABASE {ident(CONTROL_DB)} FROM PUBLIC")
        for role in ROLES:
            await conn.execute(f"GRANT CONNECT ON DATABASE {ident(CONTROL_DB)} TO {ident(role)}")
    finally:
        await conn.close()
    # pgvector is not a trusted extension: the owner role cannot create it, so the admin does (Mapping Memory,
    # migration 0011, ADR-0063).
    control = await asyncpg.connect(_with_db(admin_url, CONTROL_DB))
    try:
        await control.execute(f"CREATE EXTENSION IF NOT EXISTS {ident(VECTOR_EXTENSION)}")
    finally:
        await control.close()


async def ensure_engine_runs_role(admin_url: str, password: str) -> None:
    """``dcs_engine_runs`` (ADR-0087), and the ``engine_ro`` of every tenant already there."""
    conn = await asyncpg.connect(_with_db(admin_url, "postgres"))
    try:
        exists = await conn.fetchval("SELECT 1 FROM pg_roles WHERE rolname = $1", ENGINE_RUNS_ROLE)
        verb = "ALTER" if exists else "CREATE"
        await conn.execute(
            f"{verb} ROLE {ident(ENGINE_RUNS_ROLE)} LOGIN NOINHERIT CREATEROLE NOSUPERUSER NOCREATEDB NOREPLICATION "
            f"NOBYPASSRLS CONNECTION LIMIT 20 PASSWORD {sql_literal(scram_sha256_verifier(password))}"
        )
        for row in await conn.fetch("SELECT rolname FROM pg_roles WHERE rolname ~ $1", ENGINE_RO):
            await conn.execute(grant_engine_ro_sql(row["rolname"]))
    finally:
        await conn.close()


def alembic_config(migrator_sync_url: str) -> Config:
    # Migrations ship inside the package (src/control_api/migrations) so wheels and images carry them.
    cfg = Config()
    cfg.set_main_option("script_location", str(resources.files("control_api") / "migrations"))
    cfg.attributes["sqlalchemy_url"] = migrator_sync_url
    return cfg


def migrate(admin_url: str, owner_password: str, revision: str = "head") -> None:
    url = _with_db(admin_url, CONTROL_DB, user="dcs_control_owner", password=owner_password, driver="psycopg")
    command.upgrade(alembic_config(url), revision)


def downgrade(admin_url: str, owner_password: str, revision: str) -> None:
    url = _with_db(admin_url, CONTROL_DB, user="dcs_control_owner", password=owner_password, driver="psycopg")
    command.downgrade(alembic_config(url), revision)


async def load_catalog(admin_url: str, owner_password: str, directory: Path) -> Loaded:
    """The release's connector catalog (ADR-0128), checked, then loaded as the owner: every deploy, after the
    migrations. A seed that does not keep to the schema stops the deploy."""
    entries = read(directory)
    conn = await asyncpg.connect(
        _with_db(admin_url, CONTROL_DB, user="dcs_control_owner", password=owner_password)
    )
    try:
        return await load(conn, entries, retire_absent=True)
    finally:
        await conn.close()


def ensure_dev_bucket() -> None:
    """Local/CI only: the versioned data bucket, with Object Lock when ``DCS_OBJECT_LOCK_MODE=compliance``
    (ADR-0016; an existing dev bucket is upgraded in place). Prod buckets come from infrastructure-as-code."""
    from control_api.infra.objectstore import build_client, ensure_bucket

    client = build_client(
        os.environ.get("DCS_S3_ENDPOINT"),
        os.environ.get("DCS_S3_ACCESS_KEY", ""),
        os.environ.get("DCS_S3_SECRET_KEY", ""),
        os.environ.get("DCS_AWS_REGION", "us-east-1"),
    )
    ensure_bucket(
        client,
        os.environ.get("DCS_S3_BUCKET", "dcs-data-local"),
        object_lock=os.environ.get("DCS_OBJECT_LOCK_MODE", "none") == "compliance",
    )


def main() -> None:
    admin_url = os.environ["DCS_TENANT_ADMIN_URL"]
    passwords = {
        "dcs_control_owner": os.environ["DCS_CONTROL_OWNER_PASSWORD"],
        "dcs_control_app": os.environ["DCS_CONTROL_APP_PASSWORD"],
        "dcs_control_reader": os.environ["DCS_CONTROL_READER_PASSWORD"],
        "dcs_control_transform": os.environ["DCS_CONTROL_TRANSFORM_PASSWORD"],
        "dcs_control_mapping": os.environ["DCS_CONTROL_MAPPING_PASSWORD"],
        "dcs_control_tools": os.environ["DCS_CONTROL_TOOLS_PASSWORD"],
        "dcs_control_acquire": os.environ["DCS_CONTROL_ACQUIRE_PASSWORD"],
        "dcs_control_bridge": os.environ["DCS_CONTROL_BRIDGE_PASSWORD"],
    }
    asyncio.run(ensure_roles_and_db(admin_url, passwords))
    asyncio.run(ensure_engine_runs_role(admin_url, os.environ["DCS_ENGINE_RUNS_PASSWORD"]))
    migrate(admin_url, passwords["dcs_control_owner"])
    loaded = asyncio.run(load_catalog(admin_url, passwords["dcs_control_owner"], catalog_dir()))
    print(
        f"connector catalog: {loaded.added} added, {loaded.changed} changed, {loaded.retired} left the release"
    )
    if os.environ.get("DCS_ENV", "local") in ("local", "ci"):
        ensure_dev_bucket()
    print("control db bootstrap: ok")


if __name__ == "__main__":
    main()

"""Tenant migrations: every revision has a schema version, so the control worker rolls each one out."""

from __future__ import annotations

from pathlib import Path

import pytest
from alembic.script import ScriptDirectory

from dcs_cbm import migrate
from dcs_cbm.migrate import CBM_VERSION, HEAD_REVISION, SCHEMA_VERSIONS, alembic_config

VERSIONS = Path(migrate.__file__).parent / "migrations" / "versions"


def test_the_newest_revision_has_a_schema_version() -> None:
    script = ScriptDirectory.from_config(alembic_config("postgresql+psycopg://unused/db"))
    head = script.get_current_head()
    assert head == HEAD_REVISION, "add the new revision to SCHEMA_VERSIONS in dcs_cbm/migrate.py"
    assert SCHEMA_VERSIONS[head] == CBM_VERSION
    files = sorted(p.name[:4] for p in VERSIONS.glob("[0-9][0-9][0-9][0-9]_*.py"))
    assert files == sorted(SCHEMA_VERSIONS)
    versions = [SCHEMA_VERSIONS[r] for r in sorted(SCHEMA_VERSIONS)]
    assert len(set(versions)) == len(versions), "every revision gets its own schema version"


def test_upgrade_and_downgrade_run_alembic(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        "alembic.command.upgrade",
        lambda cfg, rev: calls.append(("up", cfg.attributes["sqlalchemy_url"], rev)),
    )
    monkeypatch.setattr(
        "alembic.command.downgrade",
        lambda cfg, rev: calls.append(("down", cfg.attributes["sqlalchemy_url"], rev)),
    )
    migrate.upgrade_tenant("postgresql+psycopg://t/db")
    migrate.downgrade_tenant("postgresql+psycopg://t/db", "0003")
    assert calls == [
        ("up", "postgresql+psycopg://t/db", "head"),
        ("down", "postgresql+psycopg://t/db", "0003"),
    ]

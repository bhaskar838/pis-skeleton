"""The acquire worker at start (ADR-0117): each connector version it ships recorded once, as ``dcs_control_acquire``;
a version released before with another spec stops it. Its OAuth activity reads the OAuth apps' secrets and no other
panel secret (ADR-0122)."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr
from sqlalchemy import select

from acquire_worker.connectors import ConnectorLoadError, ConnectorRegistry
from acquire_worker.credentials import transit_key
from acquire_worker.oauth import OAUTH_SECRETS
from acquire_worker.testing import SHOP_SPEC, Shop
from acquire_worker.worker import build_activities, build_oauth, record_versions
from control_api.audit import Actor
from control_api.config.catalog import CATALOG, oauth_client_secret_key
from control_api.config.registry import SecretsUnavailableError
from control_api.db import Database
from control_api.models import ConnectorVersion

pytestmark = pytest.mark.integration

DIGEST = "sha256:" + "cd" * 32


def connector(name: str, **spec: Any) -> type[Shop]:
    return type(name, (Shop,), {"id": name, "SPEC_DOC": {**SHOP_SPEC, "connector": name, **spec}})


@pytest.fixture
async def acquire_db(cluster: Any) -> AsyncIterator[Database]:
    db = Database(cluster.control("dcs_control_acquire"), pool_size=1)
    yield db
    await db.dispose()


async def test_each_shipped_version_is_recorded_once(acquire_db: Database, control: Any) -> None:
    name = f"shop_{uuid.uuid4().hex[:8]}"
    registry = ConnectorRegistry({name: connector(name)})
    assert await record_versions(acquire_db, registry, DIGEST) == 1
    assert await record_versions(acquire_db, registry, None) == 0  # the next start: already released
    async with control.state.db.platform_tx() as s:
        row = (
            await s.execute(select(ConnectorVersion).where(ConnectorVersion.connector_id == name))
        ).scalar_one()
    (shipped,) = registry.shipped()
    assert (row.version, row.spec_sha256, row.image_digest, row.status) == (
        "1.0.0",
        shipped.sha256,
        DIGEST,
        "active",
    )
    assert row.spec == shipped.spec


async def test_a_version_released_with_another_spec_stops_the_worker(acquire_db: Database) -> None:
    name = f"shop_{uuid.uuid4().hex[:8]}"
    await record_versions(acquire_db, ConnectorRegistry({name: connector(name)}))
    changed = ConnectorRegistry({name: connector(name, rate_limit={"strategy": "fixed", "default_rps": 1})})
    with pytest.raises(ConnectorLoadError, match="released with another spec"):
        await record_versions(acquire_db, changed)


async def test_the_worker_builds_its_activities_from_its_settings(
    control: Any, cluster: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    url = cluster.control("dcs_control_acquire")
    settings = control.settings.model_copy(update={"control_db_url": SecretStr(url)})
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    acts = build_activities(settings, ConnectorRegistry({"shop": Shop}))
    try:
        assert acts.workdir == tmp_path and acts.publisher is not None
        assert [a.__name__ for a in acts.all()] == [
            "begin",
            "extract",
            "commit",
            "commit_files",  # a drive's fetched versions (ADR-0147)
            "finish",
            "check_source",
            "browse_drive",  # a drive folder for DCS's picker (ADR-0148)
            "drop_inbox",
        ]
        assert await acts.config.get_int("wheels.raw_lock_days") > 0  # panel values, as this login
    finally:
        await acts.db.dispose()
        await acts.publisher.close()  # type: ignore[union-attr]
    monkeypatch.delenv("TMPDIR")
    acts = build_activities(settings, ConnectorRegistry({}))
    assert acts.workdir is None
    await acts.db.dispose()


async def test_the_oauth_activity_opens_the_oauth_apps_secrets_only(control: Any, cluster: Any) -> None:
    url = cluster.control("dcs_control_acquire")
    settings = control.settings.model_copy(update={"control_db_url": SecretStr(url)})
    acts = build_activities(settings, ConnectorRegistry({"shop": Shop}))
    oauth = build_oauth(settings, acts, transit_key(settings))
    actor = Actor.system("test")
    key = oauth_client_secret_key("hubspot")
    await control.state.config.set_secret(key, "app-secret-for-the-worker", actor=actor)
    try:
        assert [a.__name__ for a in oauth.all()] == ["exchange_code"] and oauth.transit is not None
        assert await oauth.config.secret(key) == "app-secret-for-the-worker"  # as this login, through RLS
        other = next(d.key for d in CATALOG if d.is_secret and not d.key.startswith(OAUTH_SECRETS))
        with pytest.raises(SecretsUnavailableError):
            await oauth.config.secret(other)
    finally:
        await control.state.config.clear_secret(key, actor=actor)
        await acts.db.dispose()
        await acts.publisher.close()  # type: ignore[union-attr]


async def test_the_worker_reads_the_operators_rate_and_nothing_else_of_the_catalog(
    control: Any, cluster: Any
) -> None:
    """M-04's lower rate (ADR-0132) reaches the limiter; the rest of the catalog is not this login's to read."""
    from sqlalchemy import text
    from sqlalchemy.exc import DBAPIError

    from acquire_worker.activities import rate_override

    async with control.state.db.platform_tx() as s:
        await s.execute(text("UPDATE connector_catalog SET rate_per_second = 1.5 WHERE id = 'razorpay'"))
    db = Database(cluster.control("dcs_control_acquire"), pool_size=1)
    try:
        async with db.org_tx(uuid.uuid4(), None) as s:
            assert await rate_override(s, "razorpay") == 1.5
            assert await rate_override(s, "hubspot") is None
            assert await rate_override(s, None) is None and await rate_override(s, "nope") is None
        with pytest.raises(DBAPIError, match="permission denied"):
            async with db.org_tx(uuid.uuid4(), None) as s:
                await s.execute(text("SELECT spec FROM connector_catalog LIMIT 1"))
    finally:
        async with control.state.db.platform_tx() as s:
            await s.execute(text("UPDATE connector_catalog SET rate_per_second = NULL WHERE id = 'razorpay'"))
        await db.dispose()

"""Pure unit tests for control-api helpers (no Docker)."""

from __future__ import annotations

import base64
import hashlib
import hmac

import pytest
from pydantic import ValidationError

from control_api.idempotency import validate_key
from control_api.infra.scram import scram_sha256_verifier
from control_api.realtime import MemoryPublisher, org_channel, user_channel
from control_api.regions import normalise_country
from control_api.routers.orgs import slugify
from control_api.schemas import BusinessProfile, InviteCreate, OrgCreate
from dcs_common.problem import ProblemError


@pytest.mark.parametrize(("raw", "code"), [("in", "IN"), (" gb ", "GB"), ("Xk", "XK")])
def test_normalise_country(raw: str, code: str) -> None:
    assert normalise_country(raw) == code


@pytest.mark.parametrize("bad", ["", "I", "IND", "1N"])
def test_country_rejects_bad_codes(bad: str) -> None:
    with pytest.raises(ValueError, match="ISO 3166"):
        normalise_country(bad)


def test_scram_verifier_matches_rfc7677_derivation() -> None:
    salt = b"0123456789abcdef"
    v = scram_sha256_verifier("pencil", salt=salt, iterations=4096)
    algo, rest = v.split("$", 1)
    iters_salt, keys = rest.split("$")
    iters, salt_b64 = iters_salt.split(":")
    stored_b64, server_b64 = keys.split(":")
    assert algo == "SCRAM-SHA-256" and iters == "4096"
    assert base64.b64decode(salt_b64) == salt
    salted = hashlib.pbkdf2_hmac("sha256", b"pencil", salt, 4096)
    client_key = hmac.new(salted, b"Client Key", hashlib.sha256).digest()
    assert base64.b64decode(stored_b64) == hashlib.sha256(client_key).digest()
    assert base64.b64decode(server_b64) == hmac.new(salted, b"Server Key", hashlib.sha256).digest()
    assert "pencil" not in v
    assert scram_sha256_verifier("pencil") != scram_sha256_verifier("pencil")  # random salt


def test_slugify() -> None:
    s = slugify("Northwind Fitness & Co.")
    assert s.startswith("northwind-fitness-co-") and len(s) == len("northwind-fitness-co-") + 4
    assert slugify("!!!").startswith("org-")


@pytest.mark.parametrize(
    ("key", "ok"),
    [
        (None, True),
        ("abcdefgh", True),
        ("a.b-c_d12", True),
        ("short", False),
        ("bad key!", False),
        ("x" * 129, False),
    ],
)
def test_idempotency_key(key: str | None, ok: bool) -> None:
    if ok:
        assert validate_key(key) == key
    else:
        with pytest.raises(ProblemError):
            validate_key(key)


def test_org_create_validation() -> None:
    assert OrgCreate(name="  Kesari  ", country="in").model_dump() == {"name": "Kesari", "country": "IN"}
    with pytest.raises(ValidationError):
        OrgCreate(name="   ", country="IN")
    with pytest.raises(ValidationError):
        OrgCreate(name="X", country="1N")


def test_business_profile_validation() -> None:
    p = BusinessProfile(
        currency="INR", timezone="Asia/Kolkata", fiscal_year_start="04-01", customer_type="B2C"
    )
    assert p.currency == "INR"
    for bad in (
        {"currency": "inr"},
        {"timezone": "Nowhere/City"},
        {"fiscal_year_start": "13-01"},
        {"unknown": 1},
        {"locations": -1},
        {"industry": "Fitness"},
        {"business_model": "freemium"},
        {"channels": ["telepathy"]},
        {"goals": ["world_peace"]},
        {"goals": ["cash_flow", "inventory", "compliance", "forecasting", "reporting", "sales_growth"]},
    ):
        with pytest.raises(ValidationError):
            BusinessProfile(**bad)  # type: ignore[arg-type]
    full = BusinessProfile(
        industry="trade.fmcg_distribution",
        business_model="distribution",
        channels=["distributors", "field_sales"],
        goals=["cash_flow", "inventory"],
        locations=3,
    )
    assert full.model_dump(exclude_none=True)["channels"] == ["distributors", "field_sales"]
    with pytest.raises(ValidationError, match="/industry: oneOf"):
        BusinessProfile(industry="Fitness")


def test_invite_email_normalised() -> None:
    assert InviteCreate(email=" Asha@Example.COM ", role="analyst").email == "asha@example.com"
    with pytest.raises(ValidationError):
        InviteCreate(email="not-an-email", role="analyst")
    with pytest.raises(ValidationError):
        InviteCreate(email="a@b.co", role="superuser")  # type: ignore[arg-type]


async def test_channels_and_memory_publisher() -> None:
    import uuid

    assert org_channel("t_abcdefghij") == "t:t_abcdefghij:events"
    with pytest.raises(ValueError, match="tenant"):
        org_channel("t:*")
    uid = uuid.UUID(int=1)
    assert user_channel(uid) == f"u:{uid}:events"
    pub = MemoryPublisher()
    await pub.publish("c", {"a": 1})
    await pub.close()
    assert pub.events == [("c", {"a": 1})]


async def test_the_audit_schedule_survives_a_worker_restart() -> None:
    import pytest
    from temporalio.client import ScheduleAlreadyRunningError
    from temporalio.service import RPCError, RPCStatusCode

    from control_api.settings import ControlSettings
    from control_api.worker import ensure_schedules

    class Client:
        def __init__(self, error: Exception | None) -> None:
            self.error, self.created = error, 0

        async def create_schedule(self, *args: object, **kwargs: object) -> None:
            self.created += 1
            if self.error is not None:
                raise self.error

    settings = ControlSettings(env="ci")
    first = Client(None)
    await ensure_schedules(first, settings)  # type: ignore[arg-type]
    assert first.created == 1
    await ensure_schedules(Client(ScheduleAlreadyRunningError()), settings)  # type: ignore[arg-type]  # restart
    already = RPCError("schedule already exists", RPCStatusCode.ALREADY_EXISTS, b"")
    await ensure_schedules(Client(already), settings)  # type: ignore[arg-type]
    unavailable = RPCError("unavailable", RPCStatusCode.UNAVAILABLE, b"")
    with pytest.raises(RPCError):
        await ensure_schedules(Client(unavailable), settings)  # type: ignore[arg-type]


async def test_the_worker_starts_one_tenant_schema_rollout_per_version() -> None:
    from temporalio.common import WorkflowIDReusePolicy
    from temporalio.exceptions import WorkflowAlreadyStartedError

    from control_api.settings import ControlSettings
    from control_api.worker import ensure_tenant_migrations, tenant_migrate_workflow_id
    from dcs_cbm import CBM_VERSION

    class Client:
        def __init__(self, already: bool) -> None:
            self.already, self.calls = already, []

        async def start_workflow(self, workflow: str, **kwargs: object) -> None:
            self.calls.append((workflow, kwargs))
            if self.already:
                raise WorkflowAlreadyStartedError(str(kwargs["id"]), workflow)

    settings = ControlSettings(env="ci")
    fresh, done = Client(False), Client(True)
    await ensure_tenant_migrations(fresh, settings)  # type: ignore[arg-type]
    await ensure_tenant_migrations(done, settings)  # type: ignore[arg-type]  # rolled out already: no error
    workflow, kwargs = fresh.calls[0]
    assert workflow == "TenantMigrateWorkflow"
    assert kwargs["id"] == tenant_migrate_workflow_id() == f"wf:tenant-migrate:platform:cbm-{CBM_VERSION}"
    assert kwargs["id_reuse_policy"] == WorkflowIDReusePolicy.ALLOW_DUPLICATE_FAILED_ONLY
    assert kwargs["task_queue"] == settings.temporal_task_queue

"""Control DB ORM models (SPEC §11.1): P0 core, P0.5 control panel, P1 sources and files, P2 LLM, P3 tools, P4 syncs."""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any, ClassVar, Literal

from sqlalchemy import (
    BigInteger,
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Integer,
    Interval,
    LargeBinary,
    Numeric,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import ARRAY, CITEXT, INET, JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from dcs_common.ids import uuid7


class Base(DeclarativeBase):
    type_annotation_map: ClassVar[dict[Any, Any]] = {dict[str, Any]: JSONB, uuid.UUID: UUID(as_uuid=True)}


def _uuid_pk() -> Mapped[uuid.UUID]:
    return mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid7)


def _created() -> Mapped[datetime]:
    return mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class Org(Base):
    __tablename__ = "org"
    id: Mapped[uuid.UUID] = _uuid_pk()
    tenant_id: Mapped[str] = mapped_column(String(16), unique=True, nullable=False)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    slug: Mapped[str] = mapped_column(Text, unique=True, nullable=False)
    country: Mapped[str] = mapped_column(String(2), nullable=False)
    region: Mapped[str] = mapped_column(Text, nullable=False)
    # provisioning | active | failed | deprovisioning | deleted
    status: Mapped[str] = mapped_column(Text, nullable=False, default="provisioning")
    plan_id: Mapped[str | None] = mapped_column(Text)
    business_profile: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    profile_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    created_at: Mapped[datetime] = _created()


class AppUser(Base):
    __tablename__ = "app_user"
    id: Mapped[uuid.UUID] = _uuid_pk()
    keycloak_sub: Mapped[str] = mapped_column(Text, unique=True, nullable=False)
    email: Mapped[str] = mapped_column(CITEXT, unique=True, nullable=False)
    name: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = _created()
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Membership(Base):
    __tablename__ = "membership"
    __table_args__ = (UniqueConstraint("org_id", "user_id"),)
    id: Mapped[uuid.UUID] = _uuid_pk()
    org_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("org.id", ondelete="CASCADE"), nullable=False)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("app_user.id", ondelete="CASCADE"), nullable=False)
    role: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False, default="active")  # active | removed
    invited_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    created_at: Mapped[datetime] = _created()
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Invite(Base):
    __tablename__ = "invite"
    id: Mapped[uuid.UUID] = _uuid_pk()
    org_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("org.id", ondelete="CASCADE"), nullable=False)
    email: Mapped[str] = mapped_column(CITEXT, nullable=False)
    role: Mapped[str] = mapped_column(Text, nullable=False)
    token_hash: Mapped[bytes] = mapped_column(LargeBinary, unique=True, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False, default="pending")  # pending|accepted|revoked
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    invited_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    accepted_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = _created()


class TenantKey(Base):
    __tablename__ = "tenant_key"
    org_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("org.id", ondelete="CASCADE"), primary_key=True)
    kms_key_arn: Mapped[str] = mapped_column(Text, nullable=False)
    wrapped_dek: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False, default="active")  # active|pending_deletion
    deletion_scheduled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = _created()
    rotated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class TenantDb(Base):
    __tablename__ = "tenant_db"
    org_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("org.id", ondelete="CASCADE"), primary_key=True)
    cluster: Mapped[str] = mapped_column(Text, nullable=False)
    db_name: Mapped[str] = mapped_column(Text, unique=True, nullable=False)
    # pending | ready | dropped | failed
    status: Mapped[str] = mapped_column(Text, nullable=False, default="pending")
    cbm_version: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = _created()
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Credential(Base):
    __tablename__ = "credential"
    id: Mapped[uuid.UUID] = _uuid_pk()
    org_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("org.id", ondelete="CASCADE"), nullable=False)
    source_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    ciphertext: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    nonce: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    aad: Mapped[str] = mapped_column(Text, nullable=False)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    rotated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = _created()


class AuditEvent(Base):
    __tablename__ = "audit_event"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    org_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    actor_type: Mapped[str] = mapped_column(Text, nullable=False)
    actor_id: Mapped[str | None] = mapped_column(Text)
    action: Mapped[str] = mapped_column(Text, nullable=False)
    target_type: Mapped[str | None] = mapped_column(Text)
    target_id: Mapped[str | None] = mapped_column(Text)
    ip: Mapped[str | None] = mapped_column(INET)
    ua: Mapped[str | None] = mapped_column(Text)
    details: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    prev_hash: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    hash: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)


class AuditVerificationRun(Base):
    __tablename__ = "audit_verification_run"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    ran_at: Mapped[datetime] = _created()
    chain: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    ok: Mapped[bool] = mapped_column(Boolean, nullable=False)
    checked: Mapped[int] = mapped_column(Integer, nullable=False)
    last_event_id: Mapped[int | None] = mapped_column(BigInteger)
    last_hash: Mapped[bytes | None] = mapped_column(LargeBinary)
    first_bad_id: Mapped[int | None] = mapped_column(BigInteger)
    reason: Mapped[str | None] = mapped_column(Text)


def _utcnow() -> datetime:
    return datetime.now(UTC)


class Notification(Base):
    """Rows for *other* users are inserted under RLS; Postgres applies the SELECT policy to RETURNING rows, so
    every column is generated client-side and the INSERT never needs RETURNING."""

    __tablename__ = "notification"
    __mapper_args__ = {"eager_defaults": False}  # noqa: RUF012
    id: Mapped[uuid.UUID] = _uuid_pk()
    org_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("org.id", ondelete="CASCADE"), nullable=False)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("app_user.id", ondelete="CASCADE"), nullable=False)
    type: Mapped[str] = mapped_column(Text, nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, server_default=func.now(), nullable=False
    )


class NotificationPreference(Base):
    __tablename__ = "notification_preference"
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("app_user.id", ondelete="CASCADE"), primary_key=True
    )
    org_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("org.id", ondelete="CASCADE"), primary_key=True)
    event_type: Mapped[str] = mapped_column(Text, primary_key=True)
    email: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    in_app: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)


class FeatureFlag(Base):
    __tablename__ = "feature_flag"
    key: Mapped[str] = mapped_column(Text, primary_key=True)
    scope: Mapped[str] = mapped_column(Text, primary_key=True)  # global | plan | org
    scope_id: Mapped[str] = mapped_column(Text, primary_key=True, default="")
    value: Mapped[Any] = mapped_column(JSONB, nullable=False)
    updated_by: Mapped[str | None] = mapped_column(Text)
    updated_at: Mapped[datetime] = _created()


class IdempotencyRecord(Base):
    __tablename__ = "idempotency_record"
    principal: Mapped[str] = mapped_column(Text, primary_key=True)
    route: Mapped[str] = mapped_column(Text, primary_key=True)
    key: Mapped[str] = mapped_column(Text, primary_key=True)
    status_code: Mapped[int] = mapped_column(Integer, nullable=False)
    response: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = _created()


# ---------------------------------------------------------------- control panel (Phase 0.5, migration 0002)
def _now() -> datetime:
    return datetime.now(UTC)


class Region(Base):
    __tablename__ = "region"
    code: Mapped[str] = mapped_column(Text, primary_key=True)  # AWS region code
    name: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)  # active | planned | disabled
    sort: Mapped[int] = mapped_column(Integer, nullable=False, default=100)
    updated_by: Mapped[str | None] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_now)


class Country(Base):
    __tablename__ = "country"
    code: Mapped[str] = mapped_column(Text, primary_key=True)  # ISO 3166-1 alpha-2 (+ XK)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    region_code: Mapped[str] = mapped_column(Text, ForeignKey("region.code"), nullable=False)
    signup_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    updated_by: Mapped[str | None] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_now)


class PlatformSetting(Base):
    __tablename__ = "platform_setting"
    key: Mapped[str] = mapped_column(Text, primary_key=True)
    value: Mapped[Any] = mapped_column(JSONB, nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    updated_by: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class PlatformSettingHistory(Base):
    __tablename__ = "platform_setting_history"
    __table_args__ = (UniqueConstraint("key", "version"),)
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    key: Mapped[str] = mapped_column(Text, nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    action: Mapped[str] = mapped_column(
        Text, nullable=False
    )  # set | reset | revert | secret_set | secret_cleared
    value: Mapped[Any | None] = mapped_column(JSONB)
    changed_by: Mapped[str] = mapped_column(Text, nullable=False)
    changed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class PlatformSecret(Base):
    __tablename__ = "platform_secret"
    key: Mapped[str] = mapped_column(Text, primary_key=True)
    ciphertext: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    nonce: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    key_ref: Mapped[str] = mapped_column(Text, nullable=False)
    wrapped_dek: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    updated_by: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


# ---------------------------------------------------------------- sources and files (Phase 1, migration 0003)
class Source(Base):
    __tablename__ = "source"
    id: Mapped[uuid.UUID] = _uuid_pk()
    org_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("org.id", ondelete="CASCADE"), nullable=False)
    catalog_id: Mapped[str | None] = mapped_column(Text)
    # upload | email | sftp | api | database | bridge | browser | concierge
    channel: Mapped[str] = mapped_column(Text, nullable=False)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    config: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)  # never secrets
    # active | paused | error | needs_reauth (a refused token, ADR-0117) | deleted
    status: Mapped[str] = mapped_column(Text, nullable=False, default="active")
    schedule: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    last_sync_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    freshness_slo: Mapped[timedelta | None] = mapped_column(Interval)
    # when its managers were told it went stale, once per episode (ADR-0125)
    stale_notified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    created_at: Mapped[datetime] = _created()
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class SyncRun(Base):
    __tablename__ = "sync_run"
    id: Mapped[uuid.UUID] = _uuid_pk()
    org_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("org.id", ondelete="CASCADE"), nullable=False)
    source_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("source.id", ondelete="CASCADE"), nullable=False)
    # The received file this run ingested (ADR-0039); null for runs not about one file (scheduled syncs, P4).
    upload_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("upload.id", ondelete="SET NULL"))
    workflow_id: Mapped[str | None] = mapped_column(Text)
    trigger: Mapped[str] = mapped_column(
        Text, nullable=False
    )  # upload|email|sftp|schedule|manual|concierge|webhook
    # queued | running | succeeded | partial | failed | quarantined | cancelled
    status: Mapped[str] = mapped_column(Text, nullable=False, default="queued")
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    stats: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    error: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    created_at: Mapped[datetime] = _created()


class ConnectorVersion(Base):
    """A connector version a release ships (SPEC §11.1, ADR-0117): its Connector Spec v1, never changed."""

    __tablename__ = "connector_version"
    connector_id: Mapped[str] = mapped_column(Text, primary_key=True)
    version: Mapped[str] = mapped_column(Text, primary_key=True)
    spec: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    spec_sha256: Mapped[str] = mapped_column(Text, nullable=False)
    image_digest: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text, nullable=False, default="active")  # active | retired
    released_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class CatalogEntry(Base):
    """A system DCS knows of (SPEC §5.3, ADR-0128), from the release's seed: written by the deploy's load alone, but
    ``enabled`` and the ``operator_*`` values and ``rate_per_second`` (M-04's, ADR-0132). The search's columns
    (``names``, ``search``) stay in SQL."""

    __tablename__ = "connector_catalog"
    id: Mapped[str] = mapped_column(Text, primary_key=True)
    display_name: Mapped[str] = mapped_column(Text, nullable=False)
    categories: Mapped[list[str]] = mapped_column(ARRAY(Text), nullable=False)
    deployment: Mapped[str] = mapped_column(Text, nullable=False)
    coverage: Mapped[str] = mapped_column(Text, nullable=False)
    connector_id: Mapped[str | None] = mapped_column(Text)
    spec: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    verified_source: Mapped[str | None] = mapped_column(Text)
    verified_at: Mapped[date | None] = mapped_column(Date)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    in_release: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    operator_aliases: Mapped[list[str]] = mapped_column(ARRAY(Text), nullable=False, default=list)
    operator_notes: Mapped[str | None] = mapped_column(Text)
    rate_per_second: Mapped[Decimal | None] = mapped_column(Numeric)
    operator_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    loaded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class CatalogCandidate(Base):
    """A tool an organisation named that the catalog did not know (SPEC §11.1, ADR-0128); P4-T3 writes them."""

    __tablename__ = "catalog_candidate"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("org.id"), nullable=False)
    raw_name: Mapped[str] = mapped_column(Text, nullable=False)
    name_key: Mapped[str] = mapped_column(
        Text, nullable=False
    )  # ``catalog.normalise(raw_name)``, once per org
    normalized_guess: Mapped[str | None] = mapped_column(Text, ForeignKey("connector_catalog.id"))
    status: Mapped[str] = mapped_column(
        Text, nullable=False, default="new"
    )  # new | merged | researching | rejected
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class AcquisitionPlanItem(Base):
    """What the Acquisition Router decided for one tool an organisation listed (SPEC §5.2, ADR-0129)."""

    __tablename__ = "acquisition_plan_item"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("org.id"), nullable=False)
    key: Mapped[str] = mapped_column(Text, nullable=False)  # the entry's ID, or ``free:`` and the name's key
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    tool_label: Mapped[str] = mapped_column(Text, nullable=False)
    deployment: Mapped[str | None] = mapped_column(Text)
    catalog_id: Mapped[str | None] = mapped_column(Text, ForeignKey("connector_catalog.id"))
    match: Mapped[str] = mapped_column(Text, nullable=False)  # picked | name | none
    suggested_id: Mapped[str | None] = mapped_column(Text, ForeignKey("connector_catalog.id"))
    suggested_by: Mapped[str | None] = mapped_column(Text)  # trigram | model
    candidate_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("catalog_candidate.id")
    )
    channel: Mapped[str] = mapped_column(Text, nullable=False)
    complement: Mapped[str | None] = mapped_column(Text)
    options: Mapped[list[str]] = mapped_column(ARRAY(Text), nullable=False, default=list)
    coverage: Mapped[str | None] = mapped_column(Text)
    missing: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list)
    effort: Mapped[str] = mapped_column(Text, nullable=False)
    connector_id: Mapped[str | None] = mapped_column(Text)
    recipe_id: Mapped[str | None] = mapped_column(Text)
    guide_id: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(
        Text, nullable=False, default="planned"
    )  # planned | connected | skipped
    source_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("source.id"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class SyncState(Base):
    """A stream's cursor (SPEC §5.4, ADR-0117): moved on only once the batch that read up to it is committed."""

    __tablename__ = "sync_state"
    source_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("source.id", ondelete="CASCADE"), primary_key=True
    )
    stream: Mapped[str] = mapped_column(Text, primary_key=True)
    org_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("org.id", ondelete="CASCADE"), nullable=False)
    cursor: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False
    )  # StreamState v1: cursor, hashed keys
    connector_version: Mapped[str] = mapped_column(Text, nullable=False)
    batch_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    sync_run_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("sync_run.id", ondelete="SET NULL"))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class SourceDiscovery(Base):
    """What a database source held when DCS last looked (P5-T2a, ADR-0154): its tables, columns and keys, sealed with
    the tenant's key (``dcs_connector_sdk.sql.catalog``); ``reason``: why the last look failed, if it did."""

    __tablename__ = "source_discovery"
    source_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("source.id", ondelete="CASCADE"), primary_key=True
    )
    org_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("org.id", ondelete="CASCADE"), nullable=False)
    looked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    reason: Mapped[str | None] = mapped_column(Text)
    found_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    tables: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    left_out: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    ciphertext: Mapped[bytes | None] = mapped_column(LargeBinary)
    nonce: Mapped[bytes | None] = mapped_column(LargeBinary)
    aad: Mapped[str | None] = mapped_column(Text)


class OAuthState(Base):
    """One sign-in at a vendor (P4-T5b, ADR-0122): bound to the organisation, the person, the source and the provider
    for ten minutes and used once. ``verifier_box``: the PKCE verifier sealed to the acquire worker's transit key."""

    __tablename__ = "oauth_state"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    org_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("org.id", ondelete="CASCADE"), nullable=False)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("app_user.id", ondelete="CASCADE"), nullable=False)
    source_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("source.id", ondelete="CASCADE"), nullable=False)
    provider: Mapped[str] = mapped_column(Text, nullable=False)
    verifier_box: Mapped[str | None] = mapped_column(Text)
    redirect_uri: Mapped[str] = mapped_column(Text, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = _created()


class BridgeAgent(Base):
    """A Bridge Agent paired with an organisation (P5-T3b, ADR-0158). The relay keeps it current; control-api only
    revokes it. ``resources``: what its owner lets DCS read there, as ``{id, adapter, label, state, engine}``.
    ``renewed_*``: its next certificate, until it first signs in with it. ``connection_id``: the one connection that
    serves it. ``update_*``: the release it was last offered, and how it stood with it (ADR-0169)."""

    __tablename__ = "bridge_agent"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    org_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("org.id", ondelete="CASCADE"), nullable=False)
    hostname: Mapped[str] = mapped_column(Text, nullable=False)
    os: Mapped[Literal["windows", "linux"]] = mapped_column(Text, nullable=False)
    architecture: Mapped[Literal["amd64", "arm64"]] = mapped_column(Text, nullable=False)
    os_version: Mapped[str] = mapped_column(Text, nullable=False, default="")
    version: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False, default="active")  # active | revoked
    cert_fingerprint: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    cert_not_after: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    renewed_fingerprint: Mapped[bytes | None] = mapped_column(LargeBinary)
    renewed_not_after: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    paired_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("app_user.id", ondelete="SET NULL"))
    paired_at: Mapped[datetime] = _created()
    connection_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    connected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_seen_at: Mapped[datetime] = _created()
    paused: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    running_jobs: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    spool_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    resources: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False, default=list)
    update_version: Mapped[str | None] = mapped_column(Text)
    # waiting | installed | rolled_back | refused_signature | refused_hash | refused_downgrade | download_failed
    update_phase: Mapped[str | None] = mapped_column(Text)
    update_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    offline_notified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("app_user.id", ondelete="SET NULL"))


class BridgePairing(Base):
    """A pairing code (P5-T3b, ADR-0158): an HMAC of it, never the code, and the agent it made once used."""

    __tablename__ = "bridge_pairing"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    org_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("org.id", ondelete="CASCADE"), nullable=False)
    created_by: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("app_user.id", ondelete="CASCADE"), nullable=False
    )
    code_hmac: Mapped[bytes] = mapped_column(LargeBinary, nullable=False, unique=True)
    created_at: Mapped[datetime] = _created()
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    agent_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("bridge_agent.id", ondelete="CASCADE"))


class BridgePairingTry(Base):
    """How many pairing codes an address tried in an hour, counted by the relay (an HMAC of the address)."""

    __tablename__ = "bridge_pairing_try"
    address_hmac: Mapped[bytes] = mapped_column(LargeBinary, primary_key=True)
    hour: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    tries: Mapped[int] = mapped_column(Integer, nullable=False)


class BridgeEvent(Base):
    """What the relay did that the organisation's audit log must say, until the control worker's sweep writes it
    there."""

    __tablename__ = "bridge_event"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    org_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("org.id", ondelete="CASCADE"), nullable=False)
    agent_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("bridge_agent.id", ondelete="CASCADE"), nullable=False
    )
    kind: Mapped[str] = mapped_column(Text, nullable=False)  # paired | certificate_renewed | ...
    at: Mapped[datetime] = _created()
    ip: Mapped[Any | None] = mapped_column(INET)
    details: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)


class BridgeRelease(Base):
    """A release of the Bridge Agent (P5-T4c, ADR-0169): what DCS signed, and to how many machines in a hundred the
    relay offers it while it is active. Platform rows; a version never changes."""

    __tablename__ = "bridge_release"
    version: Mapped[str] = mapped_column(Text, primary_key=True)
    manifest: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)  # the exact bytes that were signed
    signature: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    key_id: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)  # active | paused | withdrawn
    rollout_percent: Mapped[int] = mapped_column(Integer, nullable=False)
    imported_by: Mapped[str] = mapped_column(Text, nullable=False)
    imported_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    changed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class BridgeJob(Base):
    """What DCS asks a paired machine for (P5-T3d, ADR-0160): written by the acquire worker, moved along by the relay.
    ``spec``: a serialized ``Job`` (``dcs_contracts.bridge``) whose IDs, attempt and deadline are this row's;
    ``result``: the agent's serialized ``JobFinished``; ``next_index``: every piece before it is stored."""

    __tablename__ = "bridge_job"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    org_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("org.id", ondelete="CASCADE"), nullable=False)
    agent_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("bridge_agent.id", ondelete="CASCADE"), nullable=False
    )
    source_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("source.id", ondelete="CASCADE"))
    sync_run_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("sync_run.id", ondelete="CASCADE"))
    resource_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    kind: Mapped[str] = mapped_column(Text, nullable=False)  # the Job's spec field: export_tally ...
    spec: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    max_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    created_at: Mapped[datetime] = _created()
    send_by: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    deadline: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    status: Mapped[str] = mapped_column(
        Text, nullable=False, default="waiting"
    )  # | sent | finished | cancelled
    attempt: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    next_index: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    received: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)  # bytes
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    outcome: Mapped[str | None] = mapped_column(Text)  # succeeded | partial | failed | cancelled | unchanged
    reason: Mapped[str | None] = mapped_column(Text)
    result: Mapped[bytes | None] = mapped_column(LargeBinary)


class BridgeChunk(Base):
    """A stored piece of a job's output (P5-T3d, ADR-0160): its bytes are at
    ``dcs_contracts.workflows.bridge_chunk_key`` until the acquire worker has read them."""

    __tablename__ = "bridge_chunk"
    job_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("bridge_job.id", ondelete="CASCADE"), primary_key=True
    )
    attempt: Mapped[int] = mapped_column(Integer, primary_key=True)
    index: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    org_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("org.id", ondelete="CASCADE"), nullable=False)
    size: Mapped[int] = mapped_column(Integer, nullable=False)
    sha256: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    compression: Mapped[str] = mapped_column(Text, nullable=False)  # none | zstd
    stored_at: Mapped[datetime] = _created()


class Upload(Base):
    """Every file that reaches DCS (browser upload, e-mail attachment, SFTP drop, staff on the tenant's behalf)."""

    __tablename__ = "upload"
    id: Mapped[uuid.UUID] = _uuid_pk()
    org_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("org.id", ondelete="CASCADE"), nullable=False)
    source_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("source.id", ondelete="CASCADE"), nullable=False)
    # upload | email | sftp | concierge | drive (a drive's fetched file, ADR-0147) | bridge (a paired machine's,
    # ADR-0160)
    channel: Mapped[str] = mapped_column(Text, nullable=False)
    created_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    filename: Mapped[str] = mapped_column(Text, nullable=False)
    content_type: Mapped[str | None] = mapped_column(Text)
    declared_size: Mapped[int | None] = mapped_column(BigInteger)
    ticket_hash: Mapped[bytes | None] = mapped_column(LargeBinary, unique=True)  # SHA-256 of the ticket only
    ticket_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    tus_id: Mapped[str | None] = mapped_column(Text, unique=True)
    staging_key: Mapped[str | None] = mapped_column(Text)
    landing_key: Mapped[str | None] = mapped_column(Text)
    size: Mapped[int | None] = mapped_column(BigInteger)
    sha256: Mapped[str | None] = mapped_column(Text)  # lowercase hex
    # ticketed | uploading | uploaded | ingesting | ingested | duplicate | quarantined | failed | expired | cancelled
    status: Mapped[str] = mapped_column(Text, nullable=False, default="ticketed")
    duplicate_of: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("upload.id", ondelete="SET NULL"))
    force_reingest: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    sync_run_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("sync_run.id", ondelete="SET NULL"))
    error: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    # E-mail channel (ADR-0036): the mail adapter's message ID; unique per source, so a redelivery finds this row.
    inbound_message_id: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = _created()
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ConsentRecord(Base):
    __tablename__ = "consent_record"
    id: Mapped[uuid.UUID] = _uuid_pk()
    org_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("org.id", ondelete="CASCADE"), nullable=False)
    source_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("source.id", ondelete="CASCADE"))
    purpose: Mapped[str] = mapped_column(Text, nullable=False)
    version: Mapped[str] = mapped_column(Text, nullable=False)
    details: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    granted_by: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    granted_at: Mapped[datetime] = _created()
    revoked_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class InboundAddress(Base):
    __tablename__ = "inbound_address"
    id: Mapped[uuid.UUID] = _uuid_pk()
    org_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("org.id", ondelete="CASCADE"), nullable=False)
    source_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("source.id", ondelete="CASCADE"), unique=True, nullable=False
    )
    local_part: Mapped[str] = mapped_column(Text, unique=True, nullable=False)
    allowed_senders: Mapped[list[str]] = mapped_column(ARRAY(CITEXT), nullable=False, default=list)
    status: Mapped[str] = mapped_column(Text, nullable=False, default="active")  # active | disabled
    created_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    created_at: Mapped[datetime] = _created()
    rotated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_received_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_refused_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_refused_reason: Mapped[str | None] = mapped_column(Text)  # a reason slug, never sender or subject
    refused_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class SftpKey(Base):
    __tablename__ = "sftp_key"
    id: Mapped[uuid.UUID] = _uuid_pk()
    org_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("org.id", ondelete="CASCADE"), nullable=False)
    source_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("source.id", ondelete="CASCADE"), nullable=False)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    public_key: Mapped[str] = mapped_column(Text, nullable=False)
    fingerprint: Mapped[str] = mapped_column(Text, nullable=False)  # "SHA256:<base64>"
    status: Mapped[str] = mapped_column(Text, nullable=False, default="active")  # active | revoked
    created_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    created_at: Mapped[datetime] = _created()
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ConciergeCase(Base):
    __tablename__ = "concierge_case"
    id: Mapped[uuid.UUID] = _uuid_pk()
    org_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("org.id", ondelete="CASCADE"), nullable=False)
    source_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("source.id", ondelete="SET NULL"))
    kind: Mapped[str] = mapped_column(Text, nullable=False)  # e.g. unsupported_format, oversize_backup
    # open | in_progress | waiting_tenant | resolved | closed
    status: Mapped[str] = mapped_column(Text, nullable=False, default="open")
    assignee: Mapped[str | None] = mapped_column(Text)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    created_at: Mapped[datetime] = _created()
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class LlmCallRecord(Base):
    """One request to a model (ADR-0048); append-only. Never prompt or answer text."""

    __tablename__ = "llm_call"
    id: Mapped[uuid.UUID] = _uuid_pk()
    org_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("org.id", ondelete="CASCADE"), nullable=False)
    task: Mapped[str] = mapped_column(Text, nullable=False)
    prompt_version: Mapped[str] = mapped_column(Text, nullable=False)
    provider: Mapped[str] = mapped_column(Text, nullable=False)
    model: Mapped[str] = mapped_column(Text, nullable=False)
    region: Mapped[str] = mapped_column(Text, nullable=False)
    attempt: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)  # ok | invalid | refused | error
    tokens_in: Mapped[int] = mapped_column(Integer, nullable=False)
    tokens_out: Mapped[int] = mapped_column(Integer, nullable=False)
    cost_micros: Mapped[int] = mapped_column(BigInteger, nullable=False)  # millionths of a US dollar
    latency_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    dataset_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    error: Mapped[str | None] = mapped_column(Text)
    ts: Mapped[datetime] = _created()


class LlmResponseRecord(Base):
    """A model's valid answer, reused for the same prompt by the same organisation (ADR-0056). Never prompt text."""

    __tablename__ = "llm_response"
    org_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("org.id", ondelete="CASCADE"), primary_key=True, nullable=False
    )
    key: Mapped[str] = mapped_column(Text, primary_key=True)  # SHA-256 hex: dcs_model_gateway.cache_key
    prompt_version: Mapped[str] = mapped_column(Text, nullable=False)
    model: Mapped[str] = mapped_column(Text, nullable=False)
    answer: Mapped[Any] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = _created()


class Tool(Base):
    """A tool in the registry (SPEC §11.1, ADR-0085): one row per tool ID, named from its newest version imported."""

    __tablename__ = "tool"
    id: Mapped[str] = mapped_column(Text, primary_key=True)  # the manifest's id: finance.revenue_by_month
    name: Mapped[str] = mapped_column(Text, nullable=False)
    category: Mapped[str] = mapped_column(Text, nullable=False)
    latest_version: Mapped[str | None] = mapped_column(Text)  # the newest published version (P3-T2b)
    status: Mapped[str] = mapped_column(Text, nullable=False, default="active")  # active | retired
    created_at: Mapped[datetime] = _created()
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ToolVersion(Base):
    """One version of a tool, imported by image digest (ADR-0085); immutable but for its status."""

    __tablename__ = "tool_version"
    __table_args__ = (UniqueConstraint("tool_id", "version"),)
    id: Mapped[uuid.UUID] = _uuid_pk()
    tool_id: Mapped[str] = mapped_column(ForeignKey("tool.id"), nullable=False)
    version: Mapped[str] = mapped_column(Text, nullable=False)
    major: Mapped[int] = mapped_column(Integer, nullable=False)
    minor: Mapped[int] = mapped_column(Integer, nullable=False)
    patch: Mapped[int] = mapped_column(Integer, nullable=False)
    prerelease: Mapped[str | None] = mapped_column(Text)
    repository: Mapped[str] = mapped_column(Text, nullable=False)
    image_digest: Mapped[str] = mapped_column(Text, unique=True, nullable=False)  # what was imported and runs
    manifest: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    eri_version: Mapped[str] = mapped_column(Text, nullable=False)
    image: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)  # oci.Image.facts(): no env values
    contract_test: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    # imported | published | rejected | retired
    status: Mapped[str] = mapped_column(Text, nullable=False, default="imported")
    imported_by: Mapped[str] = mapped_column(Text, nullable=False)
    imported_at: Mapped[datetime] = _created()
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    retired_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ToolkitRecommendation(Base):
    """One version of an organisation's toolkit recommendation (SPEC §7.3, ADR-0092); append-only."""

    __tablename__ = "toolkit_recommendation"
    __table_args__ = (UniqueConstraint("org_id", "version"),)
    id: Mapped[uuid.UUID] = _uuid_pk()
    org_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("org.id", ondelete="CASCADE"), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    drp_hash: Mapped[str | None] = mapped_column(Text)  # the DRP snapshot read; None before the first load
    drp_generated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    profile_version: Mapped[int] = mapped_column(Integer, nullable=False)
    scorer: Mapped[str] = mapped_column(Text, nullable=False)
    settings: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)  # thresholds and the primary cap
    tools: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)  # tool ID -> version assessed
    items: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False)
    content_hash: Mapped[str] = mapped_column(Text, nullable=False)
    reasons: Mapped[list[str]] = mapped_column(ARRAY(Text), nullable=False, default=list)
    created_at: Mapped[datetime] = _created()


class ToolActivation(Base):
    """A tool in an organisation's toolkit (SPEC §7.4, ADR-0093): its tier and the minor version it is pinned to."""

    __tablename__ = "tool_activation"
    __table_args__ = (UniqueConstraint("org_id", "tool_id"),)
    id: Mapped[uuid.UUID] = _uuid_pk()
    org_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("org.id", ondelete="CASCADE"), nullable=False)
    tool_id: Mapped[str] = mapped_column(ForeignKey("tool.id"), nullable=False)
    pinned_version: Mapped[str] = mapped_column(Text, nullable=False)  # major.minor
    tier: Mapped[str] = mapped_column(Text, nullable=False)  # PRIMARY | ADDON
    status: Mapped[str] = mapped_column(Text, nullable=False, default="active")  # active | paused
    # None is SQL NULL (the release's default), never JSON null, which the table's check refuses
    schedule: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    recommendation_version: Mapped[int] = mapped_column(Integer, nullable=False)
    activated_by: Mapped[str] = mapped_column(Text, nullable=False)
    activated_at: Mapped[datetime] = _created()
    updated_at: Mapped[datetime] = _created()


class SandboxAlert(Base):
    """An alert an organisation was sent about its sandbox minutes for a month (P3-T7d2, ADR-0104): ``alert`` at 80%
    of the quota, ``spent`` at all of it; one row each per month, so each goes out once."""

    __tablename__ = "sandbox_alert"
    org_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("org.id", ondelete="CASCADE"), primary_key=True)
    month: Mapped[date] = mapped_column(Date, primary_key=True)
    level: Mapped[str] = mapped_column(Text, primary_key=True)  # alert | spent
    minutes: Mapped[Decimal] = mapped_column(Numeric(12, 1), nullable=False)
    quota: Mapped[int] = mapped_column(Integer, nullable=False)
    sent_at: Mapped[datetime] = _created()


class SandboxUsage(Base):
    """Sandbox time one attempt of a tool run used (P3-T6b, ADR-0094): written once by the tool runner, summed per
    organisation and month by Postgres (the quota is P3-T7d's)."""

    __tablename__ = "sandbox_usage"
    org_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("org.id", ondelete="CASCADE"), primary_key=True)
    run_id: Mapped[str] = mapped_column(Text, primary_key=True)
    attempt: Mapped[int] = mapped_column(Integer, primary_key=True)
    tool_id: Mapped[str] = mapped_column(Text, nullable=False)
    tool_version: Mapped[str] = mapped_column(Text, nullable=False)
    seconds: Mapped[Decimal] = mapped_column(Numeric(10, 3), nullable=False)
    ended_at: Mapped[datetime] = _created()

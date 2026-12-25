"""Public API models (OpenAPI → generated TS client via ``make codegen``)."""

from __future__ import annotations

import re
import uuid
from datetime import UTC, date, datetime, timedelta
from typing import Annotated, Any, Final, Generic, Literal, TypeVar
from zoneinfo import available_timezones

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, field_validator, model_validator

from dcs_contracts.business_profile import profile_errors
from dcs_contracts.llm import LlmMode

CustomerRole = Literal["owner", "admin", "data_manager", "analyst", "viewer", "billing"]
_EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,255}\.[A-Za-z]{2,}$")

T = TypeVar("T")


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Page(BaseModel, Generic[T]):
    items: list[T]
    next_cursor: str | None = None


# ------------------------------------------------------------------------------------------ me / orgs
class UserOut(BaseModel):
    id: uuid.UUID
    email: str
    name: str | None


class MembershipSummary(BaseModel):
    membership_id: uuid.UUID
    org_id: uuid.UUID
    org_name: str
    org_slug: str
    org_status: str
    tenant_id: str
    region: str
    role: CustomerRole
    permissions: list[str]
    mfa_required: bool


class MeOut(BaseModel):
    user: UserOut
    session_mfa: bool
    email_verified: bool
    memberships: list[MembershipSummary]


class OrgCreate(Strict):
    name: str = Field(min_length=1, max_length=200)
    country: str = Field(min_length=2, max_length=2, description="ISO 3166-1 alpha-2; fixes the data region")

    @field_validator("name")
    @classmethod
    def _strip(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("name must not be blank")
        return v

    @field_validator("country")
    @classmethod
    def _country(cls, v: str) -> str:
        if not v.isalpha():
            raise ValueError("country must be two letters")
        return v.upper()


class BusinessProfile(Strict):
    """Business profile (O-01 and G-01). The codes are Business Profile v1's (``contracts/business_profile.v1.json``,
    ADR-0038); the options with their labels are at ``GET /v1/business-profile/options``."""

    industry: str | None = Field(default=None, max_length=100, description="An industry code")
    business_model: str | None = Field(default=None, max_length=100, description="A business model code")
    customer_type: Literal["B2B", "B2C", "both"] | None = None
    size_band: Literal["1-10", "11-50", "51-200", "201-1000", "1000+"] | None = None
    locations: int | None = Field(default=None, ge=0, le=100_000)
    channels: list[str] = Field(default_factory=list, max_length=10, description="Sales channel codes")
    currency: str | None = Field(default=None, pattern=r"^[A-Z]{3}$")
    fiscal_year_start: str | None = Field(default=None, pattern=r"^(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])$")
    timezone: str | None = None
    goals: list[str] = Field(default_factory=list, max_length=5, description="Goal codes, at most five")

    @field_validator("timezone")
    @classmethod
    def _tz(cls, v: str | None) -> str | None:
        if v is not None and v not in available_timezones():
            raise ValueError("unknown IANA timezone")
        return v

    @model_validator(mode="after")
    def _contract(self) -> BusinessProfile:
        errors = profile_errors(self.model_dump(exclude_none=True))
        if errors:
            raise ValueError("not a Business Profile v1: " + "; ".join(errors))
        return self


class ProfileOption(BaseModel):
    code: str
    label: str
    group: str | None = Field(default=None, description="The heading an industry is listed under")


class BusinessProfileOptionsOut(BaseModel):
    """The vocabularies of Business Profile v1, in the contract's order."""

    industries: list[ProfileOption]
    business_models: list[ProfileOption]
    customer_types: list[ProfileOption]
    size_bands: list[ProfileOption]
    channels: list[ProfileOption]
    goals: list[ProfileOption]
    max_goals: int


class OrgOut(BaseModel):
    id: uuid.UUID
    tenant_id: str
    name: str
    slug: str
    country: str
    region: str
    status: str
    plan_id: str | None
    business_profile: dict[str, Any]
    profile_version: int
    created_at: datetime


class OrgProfilePatch(Strict):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    business_profile: BusinessProfile | None = None


# --------------------------------------------------------------------------------------- team
class MemberOut(BaseModel):
    id: uuid.UUID
    user_id: uuid.UUID
    email: str
    name: str | None
    role: CustomerRole
    status: str
    created_at: datetime


class InviteCreate(Strict):
    email: str = Field(max_length=320)
    role: CustomerRole

    @field_validator("email")
    @classmethod
    def _email(cls, v: str) -> str:
        v = v.strip().lower()
        if not _EMAIL_RE.fullmatch(v):
            raise ValueError("invalid e-mail address")
        return v


class InviteOut(BaseModel):
    id: uuid.UUID
    email: str
    role: CustomerRole
    status: str
    expires_at: datetime
    created_at: datetime


class TeamOut(BaseModel):
    members: list[MemberOut]
    invites: list[InviteOut]


class InvitePreview(BaseModel):
    org_name: str
    role: CustomerRole
    email_hint: str
    status: Literal["pending", "expired"]
    expires_at: datetime


class MembershipPatch(Strict):
    role: CustomerRole


# ---------------------------------------------------------------------------------------- audit
class AuditEventOut(BaseModel):
    id: int
    ts: datetime
    org_id: uuid.UUID | None
    actor_type: str
    actor_id: str | None
    action: str
    target_type: str | None
    target_id: str | None
    ip: str | None
    details: dict[str, Any]


# -------------------------------------------------------------------------------- notifications
class NotificationOut(BaseModel):
    id: uuid.UUID
    type: str
    payload: dict[str, Any]
    read_at: datetime | None
    created_at: datetime


class NotificationPref(Strict):
    event_type: str
    email: bool
    in_app: bool


class NotificationPrefsOut(BaseModel):
    items: list[NotificationPref]
    event_types: dict[str, str]


class NotificationPrefsIn(Strict):
    items: list[NotificationPref] = Field(max_length=100)


# ------------------------------------------------------------------------------- flags / security
class FlagsOut(BaseModel):
    flags: dict[str, Any]


class SecuritySummary(BaseModel):
    mfa_required_roles: list[str]
    your_role_requires_mfa: bool
    session_mfa: bool
    account_console_url: str


# ---------------------------------------------------------------------------------------- admin
class TenantRow(BaseModel):
    org_id: uuid.UUID
    tenant_id: str
    name: str
    slug: str
    region: str
    status: str
    plan_id: str | None
    db_status: str | None
    created_at: datetime


class StaffSourceOut(BaseModel):
    """A tenant's source as staff see it in M-03 (ADR-0040): numbers only, never the name the tenant gave it."""

    id: uuid.UUID
    channel: str
    status: str
    created_at: datetime
    files: int
    runs: int
    rows: int
    problems: int = Field(description="Failed or quarantined runs in the last 7 days")
    last_success_at: datetime | None
    last_run_status: str | None
    last_run_at: datetime | None


class StaffRunOut(BaseModel):
    """One of a tenant's recent runs in M-03: what happened, never the file's name or content."""

    id: uuid.UUID
    source_id: uuid.UUID
    channel: str
    status: str
    trigger: str
    outcome: str | None
    reason: str | None
    attempt: int
    size: int | None
    format: str | None
    parser: str | None
    rows: int | None
    datasets: int | None
    created_at: datetime
    finished_at: datetime | None


class TenantDetail(BaseModel):
    org: OrgOut
    db: dict[str, Any] | None
    key: dict[str, Any] | None
    member_count: int
    owners: list[str]
    recent_audit: list[AuditEventOut]
    sources: list[StaffSourceOut]
    recent_runs: list[StaffRunOut] = Field(description="The 20 newest runs across the tenant's sources")


class StaffMeOut(BaseModel):
    subject: str
    email: str | None
    name: str | None
    roles: list[str]
    permissions: list[str]
    session_mfa: bool


class DeprovisionRequest(Strict):
    confirm_slug: str
    reason: str = Field(min_length=3, max_length=500)
    pending_days: int | None = Field(
        default=None,
        ge=7,
        le=30,
        description="Omit to use the panel default (chassis.deprovision_default_pending_days)",
    )


class WorkflowStarted(BaseModel):
    workflow_id: str


class DashboardOut(BaseModel):
    tenants_by_status: dict[str, int]
    tenants_by_region: dict[str, int]
    users: int
    audit_chains_failing: int
    last_verification_at: datetime | None


class VerificationRunOut(BaseModel):
    chain: uuid.UUID
    ran_at: datetime
    ok: bool
    checked: int
    first_bad_id: int | None
    reason: str | None


class FlagRow(BaseModel):
    key: str
    scope: Literal["global", "plan", "org"]
    scope_id: str
    value: Any
    updated_by: str | None
    updated_at: datetime


class FlagUpsert(Strict):
    key: str = Field(pattern=r"^[a-z][a-z0-9_.-]{1,63}$")
    scope: Literal["global", "plan", "org"]
    scope_id: str = Field(default="", max_length=64)
    value: Any


# ------------------------------------------------------------------------------- control panel (P0.5)
SettingSource = Literal["panel", "environment", "default"]


class SettingOut(BaseModel):
    key: str
    section: str
    label: str
    help: str
    type: Literal[
        "string",
        "int",
        "bool",
        "enum",
        "set",
        "email",
        "url",
        "domain",
        "money",
        "rates",
        "networks",
        "secret",
    ]
    value: Any = Field(description="Effective value; always null for secrets")
    default: Any
    source: SettingSource
    is_set: bool
    version: int = Field(description="0 when no panel value is set")
    updated_by: str | None
    updated_at: datetime | None
    min: int | None
    max: int | None
    choices: list[str]
    optional: bool
    public: bool
    used_from: str
    write_permission: str


class ConfigSectionOut(BaseModel):
    id: str
    name: str
    description: str
    settings: list[SettingOut]


class DeploymentValueOut(BaseModel):
    label: str
    is_set: bool
    value: str | None = Field(description="Shown only for values that are not sensitive")


class ConfigOut(BaseModel):
    sections: list[ConfigSectionOut]
    deployment: list[DeploymentValueOut]


class SettingUpdate(Strict):
    value: Any


class SecretUpdate(Strict):
    value: str = Field(min_length=1, max_length=4096)


class SettingHistoryOut(BaseModel):
    version: int
    action: Literal["set", "reset", "revert", "secret_set", "secret_cleared"]
    value: Any
    changed_by: str
    changed_at: datetime


RegionStatusLiteral = Literal["active", "planned", "disabled"]


class RegionOut(BaseModel):
    code: str
    name: str
    status: RegionStatusLiteral
    sort: int
    countries: int
    enabled_countries: int
    live_tenants: int


class RegionCreate(Strict):
    code: str = Field(
        pattern=r"^[a-z]{2}(-gov)?-[a-z]+-[0-9]$", description="AWS region code, e.g. sa-east-1"
    )
    name: str = Field(min_length=1, max_length=60)
    sort: int = Field(default=100, ge=0, le=10000)


class RegionUpdate(Strict):
    name: str | None = Field(default=None, min_length=1, max_length=60)
    status: RegionStatusLiteral | None = None
    sort: int | None = Field(default=None, ge=0, le=10000)


class CountryOut(BaseModel):
    code: str
    name: str
    region: str
    signup_enabled: bool


class CountryUpdate(Strict):
    region: str | None = Field(default=None, pattern=r"^[a-z]{2}(-gov)?-[a-z]+-[0-9]$")
    signup_enabled: bool | None = None


class PublicBrandOut(BaseModel):
    product_name: str
    support_email: str
    terms_url: str
    privacy_url: str


class PublicCountryOut(BaseModel):
    code: str
    name: str
    region: str


# ------------------------------------------------------------------------------- received files (P1)
_MIME_RE = re.compile(r"^[A-Za-z0-9][\w.+-]{0,63}/[A-Za-z0-9][\w.+-]{0,126}$")

UploadStatus = Literal[
    "ticketed",
    "uploading",
    "uploaded",
    "ingesting",
    "ingested",
    "duplicate",
    "quarantined",
    "failed",
    "expired",
    "cancelled",
]


class UploadTicketIn(Strict):
    filename: str = Field(min_length=1, max_length=1024, description="Display name; paths are stripped")
    size: int = Field(ge=1, description="Exact file size in bytes")
    content_type: str | None = Field(default=None, max_length=255)
    source_id: uuid.UUID | None = Field(default=None, description="An upload source; default: 'File uploads'")

    @field_validator("filename")
    @classmethod
    def _filename(cls, v: str) -> str:
        from control_api.files import clean_filename

        return clean_filename(v)

    @field_validator("content_type")
    @classmethod
    def _content_type(cls, v: str | None) -> str | None:
        # Only a hint (the ingest workflow sniffs the real type); anything malformed is dropped, not rejected.
        if v is None:
            return None
        v = v.split(";", 1)[0].strip().lower()
        return v if _MIME_RE.fullmatch(v) else None


class UploadOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    source_id: uuid.UUID
    channel: str
    filename: str
    content_type: str | None
    declared_size: int | None
    size: int | None
    sha256: str | None
    status: UploadStatus
    duplicate_of: uuid.UUID | None
    sync_run_id: uuid.UUID | None
    error: dict[str, Any] | None
    created_at: datetime
    updated_at: datetime | None


class UploadTicketOut(BaseModel):
    upload: UploadOut
    ticket: str = Field(description="Single-use; send it as tus metadata 'ticket'. Shown once.")
    expires_at: datetime
    tus_url: str = Field(description="tus endpoint to create the upload at")
    max_bytes: int


# tusd v2 HTTP hook request (only the fields we read; tusd may add more).
class _TusModel(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)


class TusStorage(_TusModel):
    type: str | None = Field(default=None, alias="Type")
    bucket: str | None = Field(default=None, alias="Bucket")
    key: str | None = Field(default=None, alias="Key")


class TusUpload(_TusModel):
    id: str = Field(default="", alias="ID")
    size: int = Field(default=0, alias="Size")
    size_is_deferred: bool = Field(default=False, alias="SizeIsDeferred")
    offset: int = Field(default=0, alias="Offset")
    metadata: dict[str, str] = Field(default_factory=dict, alias="MetaData")
    is_partial: bool = Field(default=False, alias="IsPartial")
    is_final: bool = Field(default=False, alias="IsFinal")
    storage: TusStorage | None = Field(default=None, alias="Storage")

    @field_validator("metadata", mode="before")
    @classmethod
    def _metadata(cls, v: Any) -> Any:
        return {} if v is None else v


class TusEvent(_TusModel):
    upload: TusUpload = Field(alias="Upload")


class TusHook(_TusModel):
    type: str = Field(alias="Type")
    event: TusEvent = Field(alias="Event")


# ------------------------------------------------------------------------------- e-mail-in (ADR-0036)
InboundStatus = Literal["active", "disabled"]
MAX_ALLOWED_SENDERS = 100


class InboundAddressOut(BaseModel):
    id: uuid.UUID
    source_id: uuid.UUID
    address: str = Field(description="The full address to send files to: <local_part>@<domain>")
    local_part: str
    domain: str = Field(description="Panel setting wheels.email_in_domain")
    allowed_senders: list[str] = Field(
        description="Mailboxes or @domains accepted besides the organisation's active members"
    )
    status: InboundStatus
    created_at: datetime
    rotated_at: datetime | None
    last_received_at: datetime | None
    last_refused_at: datetime | None
    last_refused_reason: str | None = Field(description="Why the last message was refused (a reason slug)")
    refused_count: int


class AllowedSendersIn(Strict):
    senders: list[str] = Field(
        max_length=MAX_ALLOWED_SENDERS,
        description="Each a mailbox (ap@vendor.example) or @domain (@vendor.example); stored lowercase, sorted",
    )

    @field_validator("senders")
    @classmethod
    def _senders(cls, v: list[str]) -> list[str]:
        from control_api.inbound import allowlist_entry

        return sorted({allowlist_entry(s) for s in v})


class InboundStatusIn(Strict):
    status: InboundStatus


class MailAuth(BaseModel):
    """The receiver's verdicts (Amazon SES: PASS, FAIL, GRAY, PROCESSING_FAILED). None from the dev adapter."""

    model_config = ConfigDict(extra="ignore")

    spf: str | None = Field(default=None, max_length=32)
    dkim: str | None = Field(default=None, max_length=32)
    dmarc: str | None = Field(default=None, max_length=32)
    virus: str | None = Field(default=None, max_length=32)


class MailAcceptIn(Strict):
    message_id: str = Field(min_length=1, max_length=200, pattern=r"^[A-Za-z0-9._@+=-]+$")
    size: int = Field(ge=1, description="Size of the raw message in bytes")
    mail_from: str | None = Field(default=None, max_length=320, description="Envelope sender (MAIL FROM)")
    from_: list[str] = Field(
        default_factory=list, alias="from", max_length=10, description="From header mailboxes"
    )
    subject: str | None = Field(default=None, max_length=998)
    recipients: list[str] = Field(min_length=1, max_length=100, description="Envelope recipients (RCPT TO)")
    auth: MailAuth | None = None

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    @field_validator("from_", "recipients")
    @classmethod
    def _short(cls, v: list[str]) -> list[str]:
        if any(len(a) > 320 for a in v):
            raise ValueError("an address is longer than 320 characters")
        return v


class MailRecipientAccepted(BaseModel):
    recipient: str
    upload_id: uuid.UUID
    staging_key: str
    status: UploadStatus = Field(description="Write the message to staging_key only while 'uploading'")


class MailRecipientRefused(BaseModel):
    recipient: str
    reason: str


class MailAcceptOut(BaseModel):
    accepted: list[MailRecipientAccepted]
    refused: list[MailRecipientRefused]


class MailReceivedItem(Strict):
    upload_id: uuid.UUID
    size: int = Field(ge=0)


class MailReceivedIn(Strict):
    message_id: str = Field(min_length=1, max_length=200, pattern=r"^[A-Za-z0-9._@+=-]+$")
    uploads: list[MailReceivedItem] = Field(min_length=1, max_length=100)


class MailReceivedOut(BaseModel):
    started: int


# ------------------------------------------------------------------------------------ SFTP drop (ADR-0037)
SFTP_FINGERPRINT = r"^SHA256:[A-Za-z0-9+/]{43}$"
# Why the gateway did not finish an upload; "cancelled": the client removed it.
SftpCancelReason = Literal[
    "cancelled",
    "transfer-interrupted",
    "upload-too-large",
    "transfer-out-of-order",
    "transfer-failed",
    "transfer-not-renamed",
]


class BridgePairingCodeOut(BaseModel):
    """A code that pairs one machine's Bridge Agent (P5-T3b, ADR-0158), shown this once."""

    id: uuid.UUID
    code: str = Field(description="Eight characters, typed on the machine or given to its installer")
    expires_at: datetime


class BridgeInstallerOut(BaseModel):
    """A file that installs the Bridge Agent on one kind of machine (P5-T6a, ADR-0181)."""

    name: str
    kind: Literal["msi", "deb", "rpm"]
    os: Literal["windows", "linux"]
    architecture: Literal["amd64", "arm64"]
    size_bytes: int
    sha256: str = Field(description="Hexadecimal, as sha256sum and Windows' Get-FileHash write it")
    url: str = Field(description="Where the file is; the browser fetches it from there, not from DCS's API")


class BridgeInstallersOut(BaseModel):
    """The installers of the newest release DCS offers to everyone; no version while there is none."""

    version: str | None
    released_at: datetime | None
    files: list[BridgeInstallerOut]


class BridgeResourceOut(BaseModel):
    """Something on a paired machine that its owner lets DCS read. Its address, path and password stay there."""

    id: uuid.UUID
    adapter: Literal["tally", "sql", "odbc", "files", "report_spool"]
    label: str = Field(description="What its owner called it on the machine")
    state: Literal["unknown", "ready", "unreachable", "unauthorized", "driver_missing"]
    engine: Literal["postgres", "mysql", "mariadb", "mssql", "oracle"] | None = None
    source_id: uuid.UUID | None = Field(
        default=None,
        description="A folder's or a database's: the source that reads it already. Each Tally company is a source",
    )


class BridgeAgentOut(BaseModel):
    id: uuid.UUID
    hostname: str
    os: Literal["windows", "linux"]
    os_version: str = Field(description="As the system names itself; may be empty")
    architecture: Literal["amd64", "arm64"]
    version: str = Field(description="The agent's own version")
    online: bool = Field(description="Heard within the panel's wheels.bridge_offline_minutes")
    overdue: bool = Field(
        description="Not heard for the panel's wheels.bridge_offline_notify_hours, longer than an office's night"
    )
    paused: bool = Field(
        description="Its owner paused it on the machine: it takes no work until resumed there"
    )
    last_seen_at: datetime
    paired_at: datetime
    resources: list[BridgeResourceOut]


class TallyCompanyOut(BaseModel):
    """A company open in Tally on a paired machine (P5-T8b, ADR-0164)."""

    guid: str = Field(description="Tally's own ID of the company, which a renamed company keeps")
    name: str
    books_from: date | None = Field(description="The first day of its books, when Tally says it")
    source_id: uuid.UUID | None = Field(description="The source that reads this company already")


class TallyCompaniesOut(BaseModel):
    companies: list[TallyCompanyOut] = Field(description="Those open now: Tally names no others")
    reason: str | None = Field(
        description="Why there is no answer: agent_offline, agent_paused, unreachable ..."
    )
    looking: bool = Field(description="The machine has not answered yet: ask again in a moment")


class TallyCompaniesIn(Strict):
    resource_id: uuid.UUID = Field(
        description="The Tally its owner lets DCS read, one of the agent's resources"
    )


class SftpKeyOut(BaseModel):
    id: uuid.UUID
    name: str
    algorithm: str = Field(description="ssh-ed25519, ecdsa-sha2-nistp256/384/521 or ssh-rsa")
    fingerprint: str = Field(description="SHA256:<base64>, as `ssh-keygen -l` prints it")
    created_at: datetime
    last_used_at: datetime | None = Field(description="When the key last sent a file")


class SftpAccessOut(BaseModel):
    host: str = Field(description="Panel setting wheels.sftp_host")
    port: int = Field(description="Panel setting wheels.sftp_port")
    username: str = Field(description="The organisation's slug")
    host_key: str | None = Field(
        description="The server's host key fingerprint (wheels.sftp_host_key), if set"
    )
    keys: list[SftpKeyOut] = Field(description="Active keys, oldest first")


class SftpKeyIn(Strict):
    name: str = Field(min_length=1, max_length=80, description="A label, such as the machine the key is on")
    public_key: str = Field(min_length=16, max_length=16384, description="One OpenSSH public key line (.pub)")

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        name = " ".join(v.split())
        if not name or any(ord(c) < 32 or ord(c) == 127 for c in name):
            raise ValueError("must be a short label without control characters")
        return name


class SftpLoginIn(Strict):
    username: str = Field(min_length=1, max_length=100)
    fingerprint: str = Field(pattern=SFTP_FINGERPRINT)


class SftpLoginOut(BaseModel):
    allowed: bool
    key_id: uuid.UUID | None


class SftpOpenIn(Strict):
    key_id: uuid.UUID
    filename: str = Field(min_length=1, max_length=1024, description="The last segment of the path written")


class SftpOpenOut(BaseModel):
    upload_id: uuid.UUID
    staging_key: str
    max_bytes: int = Field(description="Panel setting wheels.max_upload_mb, in bytes")


class SftpReceivedIn(Strict):
    key_id: uuid.UUID
    upload_id: uuid.UUID
    size: int = Field(ge=0)
    filename: str | None = Field(
        default=None, min_length=1, max_length=1024, description="The final name, after a rename"
    )


class SftpReceivedOut(BaseModel):
    started: bool


class SftpCancelIn(Strict):
    key_id: uuid.UUID
    upload_id: uuid.UUID
    reason: SftpCancelReason


# ------------------------------------------------------------------------------------- consent (O-04)
ConsentPurpose = Literal["data_processing", "llm_processing", "retention"]
# LlmMode (masked | off | self_hosted_only) is shared with the Model Gateway: dcs_contracts.llm (ADR-0048).


class ConsentRecordOut(BaseModel):
    id: uuid.UUID
    purpose: ConsentPurpose
    version: str = Field(description="The DPA version in force when the record was made")
    details: dict[str, Any]
    granted_by: uuid.UUID
    granted_by_email: str | None = Field(description="Who granted it, if still a known user")
    granted_at: datetime


class DpaOut(BaseModel):
    version: str = Field(description="Panel setting body.dpa_version")
    url: str | None = Field(description="Panel setting body.dpa_url")


class ConsentOut(BaseModel):
    dpa: DpaOut = Field(description="The data processing agreement in force")
    records: list[ConsentRecordOut] = Field(description="The organisation's active records, one per purpose")
    accepted: bool = Field(description="An active data_processing record exists: files may be sent")
    accepted_version: str | None = Field(description="The DPA version the organisation accepted")
    needs_review: bool = Field(description="No DPA accepted yet, or a newer version waits for an owner")
    llm_mode: LlmMode = Field(description="The active llm_processing mode (masked when none was chosen)")
    retention_landing_days: int | None = Field(
        description="Originals kept this many days after a successful parse; null = until deleted"
    )
    raw_lock_days: int = Field(
        description="Panel setting wheels.raw_lock_days: the floor no choice goes below"
    )


class ConsentIn(Strict):
    dpa_version: str = Field(min_length=1, max_length=40, description="The version shown to the owner")
    accept_dpa: Literal[True] = Field(description="The owner accepts the DPA on behalf of the organisation")
    llm_mode: LlmMode = "masked"
    retention_landing_days: Literal[90, 365] | None = None


# ---------------------------------------------------------------------------- sources (P1-T12b2, ADR-0039)
SourceStatus = Literal["active", "paused", "error", "needs_reauth"]
RunStatus = Literal["queued", "running", "succeeded", "partial", "failed", "quarantined", "cancelled"]


class RunOut(BaseModel):
    """One run of a source: for files, one ingest of one received file (S-08 sync history)."""

    id: uuid.UUID
    source_id: uuid.UUID
    status: RunStatus
    trigger: str = Field(
        description="upload | email | sftp | manual (a retry or a forced duplicate) | concierge | schedule | webhook | "
        "drive (a drive's fetched file) | bridge (a paired computer's answer)"
    )
    outcome: str | None = Field(description="Once finished: ingested | duplicate | quarantined | failed")
    reason: str | None = Field(description="Why it stopped: a reason code, explained in the upload centre")
    upload_id: uuid.UUID | None
    filename: str | None
    rows: int | None
    datasets: int | None
    retry_of: uuid.UUID | None
    retryable: bool = Field(description="POST .../retry would start it again")
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None


class RunStreamOut(BaseModel):
    """One stream of an API source's sync (S-09): counts and codes only, never a record or the vendor's words."""

    name: str
    status: Literal["read", "empty", "failed"] = Field(
        description="read: records landed; empty: nothing new; failed: nothing kept, its cursor stays"
    )
    pages: int
    records: int
    tables: int = Field(
        description="Bronze tables the stream's records filled (a child table per list field)"
    )
    reason: str | None = Field(description="When failed: a reason code (CheckReason or Bronze's limit)")
    logs: dict[str, int] = Field(description="The connector's log codes and how often each came")


class RunBridgeOut(BaseModel):
    """What a paired machine said of its own work in a sync (ADR-0168): counts only. The machine names no file."""

    adapter: str
    seen_before: int | None = Field(description="A folder's files DCS had already; null: not a folder's sync")
    still_changing: int | None = Field(
        description="Files something was still writing: the next sync takes them"
    )
    too_large: int | None = Field(description="Files larger than one file may be")


class RunDetailOut(RunOut):
    """S-09: what each step found. Counts and verdicts only: never the file's content."""

    source_name: str
    channel: str
    size: int | None
    sha256: str | None
    duplicate_of: uuid.UUID | None
    attempt: int = Field(description="1 for the first run of a file, 2 for its first retry ...")
    scan_verdict: Literal["clean", "infected"] | None
    scan_engine: str | None
    malware: str | None = Field(description="The virus scanner's name for what it found")
    format: str | None
    mime: str | None
    flags: list[str] = Field(description="encrypted | macros | corrupt, as the format check saw the file")
    parser: str | None
    parts: int | None
    detail: str | None = Field(description="The parser's explanation, free of the file's data")
    archive: dict[str, Any] | None = Field(description="An archive's counts: entries, members, parsed ...")
    batch_id: uuid.UUID | None = Field(
        description="The datasets' batch in data-api (GET /v1/datasets?batch_id=)"
    )
    streams: list[RunStreamOut] = Field(
        default_factory=list, description="An API source's sync: each stream it read, by name (P4-T9a)"
    )
    files: int | None = Field(
        description="A drive's or a paired machine's sync: how many files it handed over, each read in a run of its own"
    )
    bridge: RunBridgeOut | None = Field(default=None, description="A source's on a paired machine")


class ApiWebhookOut(BaseModel):
    """Where a source's vendor sends its webhooks; the signing secret itself is never returned again."""

    url: str = Field(description="The source's webhook URL, to paste into the vendor's settings")
    secret_at: datetime = Field(description="When the signing secret DCS holds was made")


class DrivePick(BaseModel):
    """A file picked in a drive's picker (ADR-0147): the vendor's IDs and the name it showed; never its contents."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, max_length=200, pattern=r"^[A-Za-z0-9!._:@\-]+$")
    name: str = Field(min_length=1, max_length=255)
    drive_id: str | None = Field(
        default=None, max_length=200, pattern=r"^[A-Za-z0-9!._:@\-]+$", description="OneDrive and SharePoint"
    )


class DriveFilesIn(BaseModel):
    """Every file a drive source reads, replaced (ADR-0147)."""

    model_config = ConfigDict(extra="forbid")

    files: list[DrivePick] = Field(min_length=1, max_length=50)


class PickerOut(BaseModel):
    """How the owner picks a drive source's files (ADR-0148). ``google``: Google Picker in the browser with these
    public values, the browser asking Google for its own short-lived token; ``browse``: DCS's own listing
    (``GET .../drive``); ``simulator``: the vendor simulator's picker page (development only)."""

    mode: Literal["google", "browse", "simulator"]
    client_id: str | None = None
    api_key: str | None = None
    app_id: str | None = None
    scope: str | None = None
    url: str | None = Field(default=None, description="The simulator's picker page")


class DriveEntryOut(BaseModel):
    """An item of a drive folder, for the person picking: IDs, a name, a size."""

    id: str
    name: str
    folder: bool
    size: int | None = None
    drive_id: str | None = None


class DriveListingOut(BaseModel):
    entries: list[DriveEntryOut]
    more: bool = Field(description="The folder holds more than the listing shows")
    reason: str | None = Field(description="Why the drive could not be listed (a connector's reason code)")


class ApiSourceOut(BaseModel):
    """What an API source reads and how it signs in (ADR-0118); never a secret, only whether DCS holds one."""

    connector: str = Field(description="The connector's ID (Connector Spec v1)")
    auth_type: str = Field(description="One of the connector's auth types")
    settings: dict[str, Any] = Field(description="Values of the connector's config_schema (never secrets)")
    streams: list[str] = Field(description="The streams chosen; empty: the connector's default ones")
    credential: bool = Field(description="Whether DCS holds the source's credential")
    credential_updated_at: datetime | None = Field(
        description="When the credential was stored or last replaced"
    )
    webhook: ApiWebhookOut | None = Field(
        default=None, description="The source's webhooks once it has a signing secret (ADR-0127)"
    )
    files: list[DrivePick] | None = Field(
        default=None, description="A drive source's picked files (ADR-0147); null for other connectors"
    )


class TableChoiceOut(BaseModel):
    """A table a database source reads (ADR-0154), as its owner chose it."""

    stream: str = Field(description="The table, by the name discovery gave it")
    cursor: str | None = Field(
        description="The column changes are read by; null: the table is read whole every sync"
    )
    key: list[str] = Field(description="Key columns the owner named, for a table that has no key of its own")


class CertificateOut(BaseModel):
    """What DCS shows of a certificate (ADR-0166)."""

    subject: str
    issuer: str
    names: list[str] = Field(description="The hosts it is for")
    sha256: str = Field(description="Its fingerprint, in hexadecimal")
    not_before: datetime
    not_after: datetime
    self_signed: bool


class DatabaseTlsOut(BaseModel):
    """What a database's server is trusted by (ADR-0166)."""

    mode: Literal["public", "ca", "pinned"] = Field(
        description="public: the public CAs; ca: the owner's CA; pinned: the server's one certificate"
    )
    check_name: bool = Field(description="Whether the server's certificate must name the host")
    certificates: list[CertificateOut] = Field(description="The owner's; none for public")


class ServerCertificateOut(BaseModel):
    """The certificate a database's server showed just now, unverified: for the owner to compare with their own."""

    ok: bool
    reason: str | None = Field(description="Why it could not be looked at: a reason code")
    certificate: CertificateOut | None = None
    pem: str | None = Field(default=None, description="What a pin sends back")
    can_pin: bool = Field(
        default=False,
        description="Whether DCS can pin it: false for an expired one, and, for an engine whose driver cannot, for one "
        "another CA signed (its CA is sent instead)",
    )


class SshHostKeyOut(BaseModel):
    """The key an SSH server proves itself with (ADR-0175)."""

    algorithm: str = Field(description="ssh-ed25519, ecdsa-sha2-nistp256 ...")
    fingerprint: str = Field(description="SHA256:..., as ssh-keygen -l prints it on the server")
    key: str = Field(description="One OpenSSH line; what confirms it sends back")


class ShownHostKeyOut(BaseModel):
    """The host key an owner's SSH server showed just now, for them to compare with the server's own."""

    ok: bool
    reason: str | None = Field(description="Why it could not be looked at: a reason code")
    host_key: SshHostKeyOut | None = None


class DatabaseSshOut(BaseModel):
    """The SSH server DCS reaches the database through (ADR-0175)."""

    host: str
    port: int
    user: str
    host_key: SshHostKeyOut | None = Field(
        description="As the owner confirmed it; null: DCS does not sign in yet"
    )
    public_key: str | None = Field(
        description="The public half of DCS's key for this source; null while DCS cannot say which key it holds: make "
        "a new one"
    )
    authorized_key: str | None = Field(
        description="The line for the user's ~/.ssh/authorized_keys on the server: the key opens a way to the "
        "database, and no shell or command"
    )


class DatabaseSourceOut(BaseModel):
    """What a database source reads and how it signs in (ADR-0154); never a secret, only whether DCS holds one."""

    connector: str = Field(description="The connector's ID (Connector Spec v2)")
    auth_type: str = Field(description="One of the connector's auth types")
    settings: dict[str, Any] = Field(description="Values of the connector's config_schema (never secrets)")
    tables: list[TableChoiceOut] = Field(description="The tables chosen; none: the source does not sync")
    tls: DatabaseTlsOut = Field(
        description="Through an SSH server, public means what the database offers, not verified: the tunnel protects "
        "the way there"
    )
    ssh: DatabaseSshOut | None = Field(
        default=None, description="null: DCS connects to the database directly"
    )
    credential: bool = Field(description="Whether DCS holds the source's credential")
    credential_updated_at: datetime | None = Field(
        description="When the credential was stored or last replaced"
    )
    public_key: str | None = Field(
        default=None,
        description="generated_key_pair: the public half of the key DCS signs in with, in one line, for the owner's "
        "server (ADR-0174); null while DCS cannot say which key it holds: make a new one",
    )


class TallyCompanyRef(BaseModel):
    guid: str
    name: str = Field(description="Its name when it was chosen")


class BridgeMachineOut(BaseModel):
    """The paired machine a source is read on, as DCS last heard of it."""

    hostname: str
    label: str | None = Field(description="What its owner calls what is read there; null: no longer allowed")
    online: bool
    paused: bool
    state: Literal["unknown", "ready", "unreachable", "unauthorized", "driver_missing"] | None = Field(
        description="How the software stands on it; null: its owner no longer lets DCS read it"
    )


class BridgeSourceOut(BaseModel):
    """What DCS reads on a paired machine (P5-T8b, ADR-0164): never an address, a folder's place or a password, which
    only that machine knows."""

    adapter: str = Field(
        description="tally, files (a folder), report_spool (a folder of printed reports), sql (a database) or odbc "
        "(an Access file or an ODBC data source)"
    )
    agent_id: uuid.UUID
    resource_id: uuid.UUID
    company: TallyCompanyRef | None = Field(description="A Tally's")
    from_day: date | None = Field(
        description="Vouchers from this day on; null: this financial year and the two before it"
    )
    engine: str | None = Field(
        default=None,
        description="A database's (ADR-0178): the connector whose tables it has, such as postgres; odbc for what a "
        "driver on the machine reads (ADR-0180)",
    )
    tables: list[TableChoiceOut] | None = Field(
        default=None, description="A database's: the tables chosen; none: the source does not sync"
    )
    machine: BridgeMachineOut | None = Field(description="null: the machine was revoked, choose another")


class WebhookSecretOut(BaseModel):
    """A source's new webhook signing secret (ADR-0127), shown this once: DCS keeps it sealed for the acquire worker,
    and a new one replaces it."""

    url: str = Field(description="The source's webhook URL, to paste into the vendor's settings")
    secret: str = Field(description="The signing secret, to paste into the vendor's settings beside the URL")
    header: str = Field(description="The header the vendor signs each webhook in")


class SourceScheduleOut(BaseModel):
    """A synced source's schedule (P4-T6a, ADR-0125, ADR-0154, ADR-0164): what its owner chose and the interval that
    runs."""

    kind: Literal["default", "custom", "off"] = Field(
        description="default: the panel's interval; custom: the owner's own; off: no scheduled syncs"
    )
    every_minutes: int | None = Field(
        description="The interval that runs (never below min_minutes); null when off"
    )
    default_minutes: int = Field(description="The panel's default interval for the source's channel")
    min_minutes: int = Field(description="The shortest interval an owner may choose")
    paused: bool = Field(description="Paused with the source")


class SourceFreshnessOut(BaseModel):
    """Whether a synced source's data is as fresh as its schedule promises (ADR-0125): stale once its last sync that
    landed data is older than ``slo_minutes``."""

    state: Literal["fresh", "stale", "unknown", "off"] = Field(
        description="unknown: no sync has landed yet; off: no schedule, or the source is paused"
    )
    slo_minutes: int | None = Field(description="Stale after this long without a sync that landed data")
    last_sync_at: datetime | None = Field(description="When the last sync that landed data finished")
    stale_since: datetime | None = Field(description="When it went stale, while it is")


class SourceOut(BaseModel):
    """S-01 row and S-08 overview. Numbers come from the source's runs."""

    id: uuid.UUID
    name: str
    channel: str
    status: SourceStatus
    created_at: datetime
    files: int = Field(description="Files received (not counting unused tickets or abandoned transfers)")
    runs: int
    rows: int = Field(description="Rows read by the succeeded runs")
    problems: int = Field(description="Failed or quarantined runs in the last 7 days")
    last_success_at: datetime | None
    last_run: RunOut | None
    api: ApiSourceOut | None = Field(default=None, description="An API source's configuration (channel api)")
    database: DatabaseSourceOut | None = Field(
        default=None, description="A database source's configuration (channel database, ADR-0154)"
    )
    bridge: BridgeSourceOut | None = Field(
        default=None, description="What is read on a paired machine (channel bridge, ADR-0164)"
    )
    schedule: SourceScheduleOut | None = Field(
        default=None,
        description="A synced source's schedule (an API's, a database's or a paired machine's; ADR-0125); null for "
        "other channels",
    )
    freshness: SourceFreshnessOut | None = Field(
        default=None,
        description="Whether a synced source's data is as fresh as its schedule promises (ADR-0125)",
    )


def _source_name(v: str | None) -> str | None:
    if v is None:
        return None
    v = " ".join(v.split())
    if not v:
        raise ValueError("name is empty")
    return v


StreamName = Annotated[str, Field(min_length=1, max_length=64)]
# The auth type's fields: write-only. No route returns them, nothing logs them, and control-api keeps them only
# until they are sealed to the acquire worker (ADR-0118). Values are checked against the connector's spec there.
Credentials = Annotated[
    dict[str, Any],
    Field(
        max_length=32,
        description="The auth type's fields (write-only: never returned)",
        json_schema_extra={"writeOnly": True},
    ),
]


class SourceScheduleIn(Strict):
    """A source's schedule as its owner chooses it: the panel's ``default``, a ``custom`` interval (at least the
    panel's shortest), or ``off``."""

    kind: Literal["default", "custom", "off"]
    every_minutes: int | None = Field(default=None, ge=1, le=10_080, description="custom only")

    @model_validator(mode="after")
    def _interval(self) -> SourceScheduleIn:
        if (self.kind == "custom") != (self.every_minutes is not None):
            raise ValueError("every_minutes is given for a custom schedule, and only then")
        return self


class ApiSourceIn(Strict):
    """A new API source (P4-T5a): a connector this release ships, signed in with one of its key auths, or its OAuth
    sign-in afterwards (``auth_type`` ``oauth2``, no ``credentials``; ADR-0122)."""

    channel: Literal["api"]
    connector: str = Field(pattern=r"^[a-z][a-z0-9_]{1,47}$")
    name: str = Field(min_length=1, max_length=120)
    auth_type: str = Field(min_length=1, max_length=64)
    settings: dict[str, Any] = Field(default_factory=dict)
    streams: list[StreamName] = Field(default_factory=list, max_length=100)
    credentials: Credentials = Field(default_factory=dict)

    @field_validator("name")
    @classmethod
    def _strip(cls, v: str) -> str:
        return _source_name(v) or ""


class DatabaseTlsIn(Strict):
    """What a database's server is trusted by (ADR-0166). There is no way to ask for no TLS, or for TLS unverified."""

    mode: Literal["public", "ca", "pinned"]
    certificate: str | None = Field(
        default=None,
        max_length=65_536,
        description="PEM: the CA that signs the server's certificate (ca), or the server's own (pinned)",
    )
    check_name: bool = Field(
        default=True,
        description="ca only. False: the certificate need not name the host, for a CA that signs this server alone",
    )

    @model_validator(mode="after")
    def _fits(self) -> DatabaseTlsIn:
        if (self.certificate is None) != (self.mode == "public"):
            raise ValueError("a certificate goes with ca and pinned, and with them only")
        if not self.check_name and self.mode != "ca":
            raise ValueError("check_name goes with ca only")
        return self


class DatabaseSshIn(Strict):
    """How DCS reaches a database: directly, or through an SSH server of its owner's (ADR-0175), whose own names for the
    database the settings then use. DCS signs in there with a key it makes for the source."""

    mode: Literal["direct", "tunnel"]
    host: str | None = Field(
        default=None, pattern=r"^[A-Za-z0-9._:-]{1,253}$", description="tunnel: the SSH server"
    )
    port: int = Field(default=22, ge=1, le=65535)
    user: str | None = Field(
        default=None, pattern=r"^[A-Za-z0-9._@\\+-]{1,64}$", description="tunnel: whom DCS is there"
    )
    host_key: str | None = Field(
        default=None,
        max_length=4096,
        description="The server's host key as its owner confirmed it, one OpenSSH line; null: as confirmed before for "
        "this host and port, if it was",
    )

    @model_validator(mode="after")
    def _fits(self) -> DatabaseSshIn:
        tunnel = self.mode == "tunnel"
        if (self.host is None) == tunnel or (self.user is None) == tunnel:
            raise ValueError("a host and a user go with tunnel, and with it only")
        if self.host_key is not None and not tunnel:
            raise ValueError("a host key goes with tunnel only")
        return self


class DatabaseSourceIn(Strict):
    """A new database source (P5-T2a, ADR-0154): a database connector this release ships, signed in as the read-only
    user its snippet makes. Its tables are chosen afterwards, from what DCS finds in it."""

    channel: Literal["database"]
    connector: str = Field(pattern=r"^[a-z][a-z0-9_]{1,47}$")
    name: str = Field(min_length=1, max_length=120)
    auth_type: str = Field(min_length=1, max_length=64)
    settings: dict[str, Any] = Field(default_factory=dict)
    tls: DatabaseTlsIn | None = Field(default=None, description="None: the public CAs")
    ssh: DatabaseSshIn | None = Field(default=None, description="None: directly")
    credentials: Credentials = Field(default_factory=dict)

    @field_validator("name")
    @classmethod
    def _strip(cls, v: str) -> str:
        return _source_name(v) or ""


EARLIEST_BOOKS: Final = date(1990, 1, 1)


def _books_day(v: date | None) -> date | None:
    # tomorrow, as this clock has it, is today already in the east
    if v is not None and not EARLIEST_BOOKS <= v <= datetime.now(UTC).date() + timedelta(days=1):
        raise ValueError("a day from 1990 to today")
    return v


BooksDay = Annotated[date | None, AfterValidator(_books_day)]


class TallyCompanyIn(Strict):
    guid: str = Field(min_length=1, max_length=100)
    name: str = Field(min_length=1, max_length=200)


class BridgeSourceIn(Strict):
    """A new source on a paired machine: one Tally company, chosen among those open there (P5-T8b, ADR-0164), or a
    folder (P5-T5d, ADR-0168) or a database (P5-T5b2, ADR-0178) its owner offers, by its resource alone. A database's
    tables are chosen afterwards, from what the machine finds in it."""

    channel: Literal["bridge"]
    name: str = Field(min_length=1, max_length=120)
    agent_id: uuid.UUID
    resource_id: uuid.UUID
    company: TallyCompanyIn | None = Field(default=None, description="A Tally's, and required for one")
    from_day: BooksDay = Field(
        default=None,
        description="A Tally's vouchers from this day on; null: this financial year and the two before it",
    )

    @field_validator("name")
    @classmethod
    def _strip(cls, v: str) -> str:
        return _source_name(v) or ""


class BridgeSettingsIn(Strict):
    """Where a source is read, and a company from which day: all of it, replaced. The company itself never changes:
    another one is another source."""

    agent_id: uuid.UUID
    resource_id: uuid.UUID
    from_day: BooksDay = None


NewSource = Annotated[ApiSourceIn | DatabaseSourceIn | BridgeSourceIn, Field(discriminator="channel")]
ColumnName = Annotated[str, Field(min_length=1, max_length=300)]


class TableChoiceIn(Strict):
    """One table a database source reads. It is checked against what DCS last found in the database."""

    stream: StreamName = Field(description="The table, by the name discovery gave it")
    cursor: ColumnName | None = Field(
        default=None, description="The column changes are read by; none: the table is read whole every sync"
    )
    key: list[ColumnName] = Field(
        default_factory=list,
        max_length=32,
        description="Columns that together name one row, for a table that has no key of its own",
    )


class OAuthStartOut(BaseModel):
    """A sign-in at the vendor, started (ADR-0122): where to send the browser, and until when the sign-in holds."""

    authorize_url: str = Field(
        description="The vendor's sign-in page for DCS's app, with this sign-in's state"
    )
    expires_at: datetime = Field(description="The sign-in must finish before this (ten minutes)")


class SourceCheckOut(BaseModel):
    """A source's sign-in tried now (ADR-0118): the vendor's answer as a reason code, never its words."""

    ok: bool
    reason: str | None = Field(
        description="When not ok: unauthorized | forbidden | not_found | rate_limited | unreachable | vendor_error | "
        "invalid_settings | blocked_address"
    )


class SourceSyncIn(Strict):
    full_refresh: list[StreamName] = Field(
        default_factory=list,
        max_length=200,
        description="Streams to read again from their start date, or tables to read whole again",
    )


class ConnectorStreamOut(BaseModel):
    name: str
    title: str
    description: str | None = None
    primary_key: list[str]
    cursor_field: str | None = Field(description="What a sync reads changes by; null: read whole every time")
    default: bool = Field(
        description="Chosen when a source is connected, unless the owner changes the choice"
    )


class DiscoveredStreamOut(ConnectorStreamOut):
    chosen: bool = Field(description="Whether the source reads it")


class SourceTableOut(BaseModel):
    """A table or view DCS found in a database source (ADR-0154). Names, types and the engine's own estimate: DCS
    reads no row to find them."""

    stream: str = Field(
        description="The name DCS gives the table: what a choice, a run and a dataset call it"
    )
    title: str = Field(description="The table as the database names it, its schema first")
    namespace: str | None = Field(description="Its schema, database or dataset, as the engine has them")
    kind: Literal["table", "view"]
    key: list[str] = Field(description="The columns that name one row; empty: the table has no key")
    cursors: list[str] = Field(
        description="Columns DCS would read changes by, the best first; the owner confirms one"
    )
    estimated_rows: int | None = Field(description="The engine's own estimate; null: it has none")
    column_count: int
    choice: TableChoiceOut | None = Field(description="How the source reads it; null: it does not")


class SourceColumnOut(BaseModel):
    name: str
    type: str = Field(description="As the database declares it")
    nullable: bool
    cursor: bool = Field(description="Whether changes can be read by it (a date, a time or a number)")


class SourceTableDetailOut(SourceTableOut):
    columns: list[SourceColumnOut]


class SourceTablesOut(BaseModel):
    """What a database source held when DCS last looked."""

    tables: list[SourceTableOut]
    left_out: int = Field(description="Tables found and not listed: more than DCS lists, or names that clash")
    found_at: datetime | None = Field(description="When this list was read; null: DCS has not looked yet")
    looked_at: datetime | None = Field(description="When DCS last tried, whether it could or not")
    reason: str | None = Field(
        description="Why the last look failed (a check's reason codes, or a paired machine's); the list is then the "
        "one before"
    )


class SourceDiscoverOut(BaseModel):
    """The streams a source's connector offers and which of them the source reads; a database source's tables."""

    connector: str
    version: str
    streams: list[DiscoveredStreamOut] = Field(description="Empty for a database source")
    tables: SourceTablesOut | None = Field(
        default=None, description="A database source: what it holds (ADR-0154); null for an API source"
    )
    looking: bool = Field(
        default=False,
        description="A large database still being read: ask for its tables again until looked_at changes",
    )


class ConnectorAuthFieldOut(BaseModel):
    name: str
    title: str
    secret: bool = Field(description="Write-only: never shown again once sent")
    pattern: str | None = None
    max_length: int | None = None


class ConnectorAuthOut(BaseModel):
    type: str = Field(
        description="api_key | api_key_pair | basic | bearer_token | oauth2 | generated_key_pair (DCS makes the "
        "source's key and shows its public half)"
    )
    fields: list[ConnectorAuthFieldOut] = Field(
        default_factory=list, description="Empty for oauth2 and generated_key_pair"
    )
    help: str | None = None
    provider: str | None = Field(default=None, description="oauth2: the OAuth provider")
    awaiting_approval: bool | None = Field(
        default=None,
        description="oauth2: true while the vendor has not approved DCS's app here, so its sources wait (ADR-0137)",
    )


Coverage = Literal["FULL", "PARTIAL", "EVENTS_ONLY", "EXPORT_ONLY", "NONE"]


class CatalogEntrySummaryOut(BaseModel):
    """A system the catalog knows (SPEC §5.3, ADR-0128), as a list shows it."""

    id: str
    display_name: str
    categories: list[str]
    deployment: Literal["cloud", "desktop", "self_hosted", "hybrid"]
    coverage: Coverage = Field(description="What its API reaches (§5.3's definitions)")
    connector: str | None = Field(
        description="The DCS connector that reads it, once this deployment ships it"
    )
    database: str | None = Field(
        description="The connector of the database it keeps its data in, once this deployment ships it (S-04)"
    )
    bridge: str | None = Field(
        description="The DCS Bridge adapter that reads it on its owner's computer, once S-07 offers it"
    )
    verified: bool = Field(description="False: a hypothesis, not yet checked against the vendor's docs")


class CatalogApiOut(BaseModel):
    auth: list[str]
    objects: list[str] = Field(description="What the API reaches")
    gaps: list[str] = Field(description="What it does not")
    rate_limits: str | None
    plan_requirements: str | None = Field(description="A plan or edition the API needs, in words")
    incremental: bool | None = Field(description="Whether it reads only what changed; null: not known")
    webhooks: bool | None


class CatalogFileOut(BaseModel):
    export_guide: str | None
    formats: list[str]


class CatalogEntryOut(CatalogEntrySummaryOut):
    """One system the catalog knows, whole: the release's seed and the evidence for it."""

    vendor_url: str
    aliases: list[str]
    regions: list[str]
    channels: list[Literal["api", "file", "browser", "bridge", "database"]]
    api: CatalogApiOut
    file: CatalogFileOut | None
    browser_recipe: str | None
    bridge_adapter: str | None
    database_engine: str | None
    cbm_template: str | None = Field(
        description="The mapping template family its exports and streams map with"
    )
    verified_source: str | None = Field(description="The vendor's page the entry was checked against")
    verified_at: date | None
    notes: str


# --- M-04, the connector registry (P4-T2b, ADR-0132) ---------------------------------------------------------------
class ConnectorVersionOut(BaseModel):
    version: str
    status: Literal["active", "retired"]
    released_at: datetime


class ConnectorHealthOut(BaseModel):
    """The last seven days of the connector's syncs, across every organisation: counts and reason codes only."""

    runs: int
    succeeded: int
    partial: int
    failed: int
    error_rate: float = Field(description="Failed and partial runs over finished runs; 0 with none")
    reasons: dict[str, int] = Field(description="A failed or partial run's reason code, and how many")
    last_run_at: datetime | None


class CatalogAdminEntryOut(BaseModel):
    """A catalog entry as M-04 shows it: the seed's research data and evidence, the connector's versions and health,
    and the operator's own values (the only ones staff change)."""

    id: str
    display_name: str
    categories: list[str]
    deployment: str
    coverage: Coverage
    connector: str | None = Field(
        description="The connector the seed names, or a database engine's own, shipped or not"
    )
    versions: list[ConnectorVersionOut]
    spec_rate_per_second: float | None = Field(description="The active version's rate (its spec's default)")
    verified_source: str | None
    verified_at: date | None
    in_release: bool
    enabled: bool
    operator_aliases: list[str]
    operator_notes: str | None
    rate_per_second: float | None = Field(
        description="The operator's lower rate for every source of the connector"
    )
    operator_updated_at: datetime | None
    health: ConnectorHealthOut | None = Field(description="None: no connector")


class CatalogAdminListOut(BaseModel):
    items: list[CatalogAdminEntryOut]


class CatalogEntryPatchIn(BaseModel):
    """What staff may change on an entry (plan D11): a field left out stays as it is; ``null`` clears notes or the
    rate override."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool | None = None
    operator_aliases: list[Annotated[str, Field(min_length=1, max_length=120)]] | None = Field(
        default=None, max_length=20
    )
    operator_notes: str | None = Field(default=None, max_length=2000)
    rate_per_second: float | None = Field(default=None, gt=0, le=1000)


class CatalogCandidateOut(BaseModel):
    """A name organisations typed that the catalog did not know, once per name as a search compares it."""

    name_key: str
    raw_name: str = Field(description="One spelling of it, as an owner typed it")
    organisations: int
    status: Literal["new", "merged", "researching", "rejected"]
    guess: str | None = Field(description="The entry the router's match or the model suggested, if any")
    first_seen: datetime
    last_seen: datetime


class CatalogCandidateListOut(BaseModel):
    items: list[CatalogCandidateOut]


class CandidateTriageIn(BaseModel):
    """M-04's triage of one name: merge it as an entry's alias, mark it for research, or reject it."""

    model_config = ConfigDict(extra="forbid")

    name_key: str = Field(min_length=1, max_length=120)
    action: Literal["merge", "research", "reject"]
    catalog_id: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_]{1,47}$")


Channel = Literal["API", "DATABASE", "FILE", "BROWSER", "BRIDGE", "CONCIERGE"]
Deployment = Literal["cloud", "desktop", "self_hosted"]
CATALOG_ID_PATTERN = r"^[a-z][a-z0-9_]{1,47}$"


class PlanToolIn(BaseModel):
    """One tool the owner uses (O-02): picked in the catalog's search, or typed when it is not listed."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str = Field(min_length=1, max_length=120, description="As the owner named it, or the entry's name")
    catalog_id: str | None = Field(
        default=None, pattern=CATALOG_ID_PATTERN, description="The entry picked in the search; none: typed"
    )
    deployment: Deployment | None = Field(
        default=None, description="Where it runs, when the owner said so (O-02's desktop or legacy toggle)"
    )


class ConnectorRequestIn(BaseModel):
    """A system the catalog does not list, as a person names it (S-02's "Request a connector", ADR-0144)."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str = Field(min_length=1, max_length=120, description="The system's name, as the person knows it")


class AcquisitionPlanIn(BaseModel):
    """Every tool the organisation uses: the plan is replaced by this list, and what was connected stays."""

    model_config = ConfigDict(extra="forbid")

    tools: list[PlanToolIn] = Field(min_length=1, max_length=30)


class PlanItemPatch(BaseModel):
    """O-03's checklist (ADR-0145): a tool skipped, put back, or done, with the source that brings its data."""

    model_config = ConfigDict(extra="forbid")

    status: Literal["planned", "connected", "skipped"]
    source_id: uuid.UUID | None = Field(
        default=None, description="The organisation's source that brings the tool's data; only when connected"
    )

    @model_validator(mode="after")
    def _source_only_when_connected(self) -> PlanItemPatch:
        if self.source_id is not None and self.status != "connected":
            raise ValueError("a source is named only for a connected tool")
        return self


class PlanSuggestionOut(BaseModel):
    catalog_id: str
    display_name: str
    by: Literal["trigram", "model"] = Field(description="What suggested it; the owner confirms by picking it")


class PlanItemOut(BaseModel):
    """What the Acquisition Router decided for one tool (SPEC §5.2, ADR-0129)."""

    id: uuid.UUID
    tool_label: str
    catalog_id: str | None = Field(description="The catalog entry it is; none: not known (yet)")
    display_name: str | None
    match: Literal["picked", "name", "none"] = Field(
        description="picked in the search, its name typed exactly, or not known"
    )
    suggestion: PlanSuggestionOut | None = Field(
        description="Did you mean ...? Never taken without the owner"
    )
    deployment: Deployment | None
    channel: Channel = Field(description="The channel the rules pick (§5.2)")
    built: bool = Field(
        description="Whether this deployment can bring this tool's data by that channel now; if not, the next best "
        "is offered meanwhile"
    )
    offered: Channel = Field(description="What the owner can do now: the first of `available`")
    available: list[Channel] = Field(
        description="The channel and the options the owner can use now, best first; files when there is no other"
    )
    complement: Channel | None = Field(description="For the objects the API misses (PARTIAL coverage)")
    options: list[Channel] = Field(description="Other channels the owner may choose instead")
    coverage: Coverage | None = Field(description="The API's coverage, for an API item")
    missing: list[str] = Field(description="Objects the API does not reach")
    effort: Literal["LOW", "MED", "HIGH"]
    connector_id: str | None = Field(
        description="The connector that reads it: its app's, or its database's when DATABASE is available"
    )
    recipe_id: str | None
    guide_id: str | None
    status: Literal["planned", "connected", "skipped"]
    source_id: uuid.UUID | None


class AcquisitionPlanOut(BaseModel):
    items: list[PlanItemOut]


class ConnectorWebhooksOut(BaseModel):
    streams: list[str] = Field(description="The streams webhooks bring records of")
    header: str = Field(description="The header the vendor signs each webhook in")


class ConnectorSnippetOut(BaseModel):
    """What the database's owner runs to make DCS's read-only user. ``{{user}}``, ``{{password}}`` and the settings'
    names stand for what the owner typed, filled in by the page: a password never travels to be put in a snippet."""

    language: Literal["sql", "javascript", "shell"]
    text: str
    help: str | None = None


class ConnectorDatabaseOut(BaseModel):
    """What a database connector says beyond its form (Connector Spec v2, ADR-0152)."""

    engine: str
    namespace: Literal["schema", "database", "dataset"] = Field(
        description="What the engine's tables sit in: S-04's word for it"
    )
    transport: Literal["tls", "https", "file"]
    networks: list[Literal["direct", "ssh", "bridge"]] = Field(
        description="The ways the engine can be reached"
    )
    addresses: list[str] = Field(
        description="The addresses DCS connects from in the organisation's region, for the owner's firewall; none: "
        "DCS has no fixed address there"
    )
    snippet: ConnectorSnippetOut


class ConnectorOut(BaseModel):
    """A connector this release ships (its newest version): what S-03 and S-04 draw their forms from."""

    connector: str
    version: str
    auth: list[ConnectorAuthOut]
    config_schema: dict[str, Any] = Field(description="JSON Schema of the source's settings")
    hosts: list[str] = Field(
        description="The settings that name a host DCS signs in to: one changes only with the credential typed again"
    )
    streams: list[ConnectorStreamOut]
    webhooks: ConnectorWebhooksOut | None = Field(
        default=None, description="The connector's webhooks (ADR-0127); null: it takes none"
    )
    database: ConnectorDatabaseOut | None = Field(
        default=None, description="A database connector's own block (ADR-0152); null: an API's connector"
    )


# What a patch changes of a synced source's configuration: ``streams`` an API's only, ``tables`` a database's wherever
# it is read, ``tls`` one's that DCS signs in to, ``bridge`` a paired machine's.
CONFIGURATION: Final = ("settings", "streams", "tables", "tls", "ssh", "bridge", "credentials", "schedule")


class SourcePatch(Strict):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    status: Literal["active", "paused"] | None = None
    settings: dict[str, Any] | None = Field(
        default=None, description="API and database sources: all the settings, replaced"
    )
    streams: list[StreamName] | None = Field(default=None, max_length=100, description="API sources only")
    tables: list[TableChoiceIn] | None = Field(
        default=None,
        max_length=200,
        description="Database sources only, on a paired machine too: every table to read, replaced",
    )
    tls: DatabaseTlsIn | None = Field(default=None, description="Database sources only (ADR-0166)")
    ssh: DatabaseSshIn | None = Field(default=None, description="Database sources only (ADR-0175)")
    bridge: BridgeSettingsIn | None = Field(
        default=None, description="Sources on a paired machine only (ADR-0164)"
    )
    credentials: Credentials | None = None
    schedule: SourceScheduleIn | None = Field(default=None, description="Synced sources (ADR-0125)")

    @field_validator("name")
    @classmethod
    def _strip(cls, v: str | None) -> str | None:
        return _source_name(v)

    @model_validator(mode="after")
    def _something(self) -> SourcePatch:
        if self.name is None and self.status is None and not self.configures:
            raise ValueError(
                "send a name, a status, settings, streams, tables, tls, ssh, bridge, credentials or a schedule"
            )
        return self

    @property
    def configures(self) -> bool:
        """Whether the patch changes what only a source with syncs has."""
        return any(getattr(self, f) is not None for f in CONFIGURATION)

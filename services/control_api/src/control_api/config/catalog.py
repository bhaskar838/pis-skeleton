"""The settings catalog: every operator-owned value, declared once (ADR-0011).

A declaration says what a setting is (type, bounds, default, help) and who may change it. The *value* is set by
staff in the admin panel and stored in ``platform_setting``; until then the environment variable behind
``env_attr`` (a :class:`ControlSettings` attribute) or the default applies.

Each later phase adds its settings here, in the section of the car they belong to (Wheels for Floor 1, Fuel lines
for Floor 2, Engine bay for Floor 3, Trims & options for pricing).
"""

from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from email.utils import parseaddr
from typing import Any, Final, Literal
from urllib.parse import urlsplit

from control_api.config.llm_models import DEFAULT_MAPPING_MODEL, DEFAULT_PRICES, MAPPING_MODELS, PRICE_KEYS
from control_api.world import REGIONS

SettingType = Literal[
    "string", "int", "bool", "enum", "set", "email", "url", "domain", "money", "rates", "networks", "secret"
]
Section = Literal[
    "chassis", "body", "electricals", "trims", "wheels", "fuel_lines", "engine_bay", "switchgear", "locks"
]

SECTIONS: Final[dict[Section, tuple[str, str]]] = {
    "chassis": ("Chassis", "Platform structure: regions, launch countries and global limits"),
    "body": ("Body", "What customers see: product name, contacts and legal links"),
    "electricals": ("Electricals", "Integrations, e-mail delivery and API keys"),
    "trims": ("Trims & options", "Plans, add-ons and service prices"),
    "wheels": ("Wheels", "Floor 1: how data gets in"),
    "fuel_lines": ("Fuel lines", "Floor 2: how data is shaped"),
    "engine_bay": ("Engine bay", "Floor 3: tools and the engine socket"),
    "switchgear": ("Switchgear", "Feature flags and kill switches"),
    "locks": ("Locks & keys", "Staff access, audit and security"),
}

CURRENCIES: Final[frozenset[str]] = frozenset({"INR", "GBP", "EUR", "USD"})
# The parse worker's parser families (its registry's parser names) and the archive step; a parse-worker test keeps
# this list equal to the registry (ADR-0040).
PARSER_FAMILIES: Final[tuple[str, ...]] = (
    "delimited", "printed", "spreadsheet", "structured", "columnar", "statistical", "sqlite", "access", "dbf",
    "tally", "quickbooks", "bank", "contacts", "email", "copybook", "documents", "images", "restore", "mssql",
    "archive",
)  # fmt: skip
# Tesseract languages installed in the parse-docs image (infra/docker/parse-docs.Dockerfile).
OCR_LANGUAGES: Final[tuple[str, ...]] = ("eng", "hin")
_EMAIL = re.compile(r"^[^@\s<>]+@[^@\s<>]+\.[^@\s<>]+$")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
# A DNS name of two labels or more: letters, digits and hyphens, no label starting or ending with a hyphen.
_DOMAIN = re.compile(r"^(?=.{4,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]([a-z0-9-]{0,61}[a-z0-9])?$")
_MAX_MONEY = Decimal("1000000000")
_MAX_RATE = Decimal("1000000")
_RATE_STEP = Decimal("0.000001")
_MAX_NETWORKS = 20
_WIDEST = {4: 24, 6: 64}  # an owner opens their firewall to these: never a whole provider's range


class SettingValueError(ValueError):
    """The value does not fit the setting's declaration (shown to staff as a 422)."""


@dataclass(frozen=True)
class SettingDef:
    key: str
    section: Section
    label: str
    help: str
    type: SettingType
    default: Any = None
    env_attr: str | None = None
    min: int | None = None
    max: int | None = None
    choices: tuple[str, ...] = ()
    max_length: int = 200
    optional: bool = False
    public: bool = False
    used_from: str = "P0.5"
    # A value that decides what the platform trusts (the tool signing key): written as a secret is, though readable
    guarded: bool = False

    @property
    def is_secret(self) -> bool:
        return self.type == "secret"

    @property
    def write_permission(self) -> str:
        return "platform:secrets:write" if self.is_secret or self.guarded else "platform:config:write"

    def validate(self, value: Any) -> Any:
        """Return the normalised value, or raise :class:`SettingValueError`."""
        check = getattr(self, f"_check_{self.type}")
        result: Any = check(value)
        return result

    # -- per-type checks
    def _text(self, value: Any, *, max_length: int | None = None) -> str:
        if not isinstance(value, str):
            raise SettingValueError("must be text")
        text = value.strip()
        if _CONTROL.search(text):
            raise SettingValueError("must not contain control characters")
        limit = max_length or self.max_length
        if len(text) > limit:
            raise SettingValueError(f"must be at most {limit} characters")
        if not text and not self.optional:
            raise SettingValueError("must not be empty")
        return text

    def _check_string(self, value: Any) -> str:
        return self._text(value)

    def _check_int(self, value: Any) -> int:
        if isinstance(value, bool) or not isinstance(value, int):
            raise SettingValueError("must be a whole number")
        if self.min is not None and value < self.min:
            raise SettingValueError(f"must be at least {self.min}")
        if self.max is not None and value > self.max:
            raise SettingValueError(f"must be at most {self.max}")
        return value

    def _check_bool(self, value: Any) -> bool:
        if not isinstance(value, bool):
            raise SettingValueError("must be true or false")
        return value

    def _check_enum(self, value: Any) -> str:
        if value not in self.choices:
            raise SettingValueError(f"must be one of: {', '.join(self.choices)}")
        return str(value)

    def _check_set(self, value: Any) -> list[str]:
        """Some of the choices (ADR-0040): kept in the order the choices are declared, each once. ``min`` is the
        fewest that may be picked."""
        if not isinstance(value, list | tuple) or not all(isinstance(v, str) for v in value):
            raise SettingValueError("must be a list of choices")
        unknown = sorted(set(value) - set(self.choices))
        if unknown:
            raise SettingValueError(f"unknown choice {unknown[0]!r}; choose from: {', '.join(self.choices)}")
        picked = [c for c in self.choices if c in value]
        if self.min is not None and len(picked) < self.min:
            raise SettingValueError(f"pick at least {self.min}")
        return picked

    def _check_email(self, value: Any) -> str:
        text = self._text(value, max_length=254)
        if text and not _EMAIL.match(text):
            raise SettingValueError("must be an e-mail address")
        return text.lower()

    def _check_domain(self, value: Any) -> str:
        text = self._text(value, max_length=253).lower().rstrip(".")
        if text and not _DOMAIN.match(text):
            raise SettingValueError("must be a domain name, e.g. in.example.com")
        return text

    def _check_url(self, value: Any) -> str:
        text = self._text(value, max_length=500)
        if text and not (text.startswith("https://") or text.startswith("http://localhost")):
            raise SettingValueError("must start with https://")
        return text

    def _check_money(self, value: Any) -> dict[str, str]:
        if not isinstance(value, dict):
            raise SettingValueError("must be a map of currency to amount")
        out: dict[str, str] = {}
        for currency, amount in value.items():
            if currency not in CURRENCIES:
                raise SettingValueError(f"currency must be one of: {', '.join(sorted(CURRENCIES))}")
            if isinstance(amount, bool) or not isinstance(amount, str | int):
                raise SettingValueError('amounts must be numbers written as text, e.g. "499.00"')
            try:
                dec = Decimal(str(amount))
            except InvalidOperation:
                raise SettingValueError(f"{currency}: not a number") from None
            if not dec.is_finite() or dec < 0 or dec >= _MAX_MONEY or dec != dec.quantize(Decimal("0.01")):
                raise SettingValueError(
                    f"{currency}: must be between 0 and 999999999.99 with at most 2 decimals"
                )
            out[currency] = f"{dec:.2f}"
        return out

    def _check_rates(self, value: Any) -> dict[str, str]:
        """A number for every choice (ADR-0048), such as a price per model and region. Numbers are written as text,
        like money, and kept without trailing zeros."""
        if not isinstance(value, dict):
            raise SettingValueError("must be a map of entry to number")
        unknown = sorted(set(value) - set(self.choices))
        if unknown:
            raise SettingValueError(f"unknown entry {unknown[0]!r}")
        missing = [c for c in self.choices if c not in value]
        if missing:
            raise SettingValueError(f"{missing[0]}: a number is needed for every entry")
        out: dict[str, str] = {}
        for key in self.choices:
            amount = value[key]
            if isinstance(amount, bool) or not isinstance(amount, str | int):
                raise SettingValueError(f'{key}: numbers are written as text, e.g. "1.25"')
            try:
                dec = Decimal(str(amount).strip())
            except InvalidOperation:
                raise SettingValueError(f"{key}: not a number") from None
            if not dec.is_finite() or dec < 0 or dec >= _MAX_RATE or dec != dec.quantize(_RATE_STEP):
                raise SettingValueError(f"{key}: must be between 0 and 999999.999999 with at most 6 decimals")
            out[key] = f"{dec.normalize():f}"
        return out

    def _check_networks(self, value: Any) -> list[str]:
        """Public IP addresses, or small ranges of them (ADR-0166), each once, in the order given."""
        if not isinstance(value, list | tuple) or not all(isinstance(v, str) for v in value):
            raise SettingValueError("must be a list of addresses")
        out: list[str] = []
        for i, text in enumerate((v.strip() for v in value), start=1):
            try:
                network = ipaddress.ip_network(text)
            except ValueError:
                raise SettingValueError(
                    f"line {i}: not an IP address, nor a range such as 13.232.10.16/28"
                ) from None
            if not network.is_global or network.is_multicast:
                raise SettingValueError(f"line {i}: not a public address")
            if network.prefixlen < _WIDEST[network.version]:
                raise SettingValueError(f"line {i}: a range of at most /{_WIDEST[network.version]}")
            written = str(network.network_address) if network.num_addresses == 1 else str(network)
            if written not in out:
                out.append(written)
        if len(out) > _MAX_NETWORKS:
            raise SettingValueError(f"at most {_MAX_NETWORKS} addresses")
        return out

    def _check_secret(self, value: Any) -> str:
        if not isinstance(value, str) or not value or len(value) > 4096:
            raise SettingValueError("must be 1-4096 characters")
        return value


def _signing_key(text: str) -> str:
    from control_api.cosign import public_key  # reads the registry; the catalog loads first

    if text:
        try:
            public_key(text)
        except ValueError as e:
            raise SettingValueError(f"{e}: paste cosign.pub, an ECDSA public key") from None
    return text


def _mail_from(text: str) -> str:
    _name, addr = parseaddr(text)
    if not _EMAIL.match(addr):
        raise SettingValueError('must look like "Name <address@example.com>"')
    return text


def _folder_url(text: str) -> str:
    try:
        parts = urlsplit(text)
    except ValueError:
        parts = urlsplit("")
    if not parts.hostname or parts.username is not None or parts.query or parts.fragment:
        raise SettingValueError("must be a plain address, e.g. https://downloads.example.com/bridge/")
    if not parts.path.endswith("/"):
        raise SettingValueError("must end with /")
    return text


def oauth_client_id_key(provider: str) -> str:
    return f"electricals.oauth_{provider}_client_id"


def oauth_client_secret_key(provider: str) -> str:
    return f"electricals.oauth_{provider}_client_secret"


def oauth_app_id_key(provider: str) -> str:
    return f"electricals.oauth_{provider}_app_id"


def oauth_apps() -> list[SettingDef]:
    """Electricals: each OAuth provider's app (ADR-0122), its client ID and secret, set by staff admins only, and
    for a provider whose sign-in page names the app by an ID of its own (Amazon's application ID, ADR-0137) that ID.
    The provider files (``dcs_connector_sdk.oauth``) name them; a provider without its app cannot be signed in to."""
    from dcs_connector_sdk.oauth import load_providers

    settings: list[SettingDef] = []
    for provider in load_providers().values():
        settings += [
            SettingDef(
                oauth_client_id_key(provider.id),
                "electricals",
                f"{provider.title} app: client ID",
                f"The client ID of DCS's {provider.title} app, registered with the OAuth callback address. Empty: "
                f"{provider.title} sources cannot be connected (ADR-0122).",
                "string",
                "",
                max_length=300,
                optional=True,
                used_from="P4",
                guarded=True,  # which app the owners sign in to is a staff admin's choice, as its secret is
            ),
            SettingDef(
                oauth_client_secret_key(provider.id),
                "electricals",
                f"{provider.title} app: client secret",
                "Write-only. Stored encrypted; only the acquire worker opens it, to exchange and refresh tokens.",
                "secret",
                None,
                used_from="P4",
            ),
        ]
        if provider.app_id_param is not None:
            settings.append(
                SettingDef(
                    oauth_app_id_key(provider.id),
                    "electricals",
                    f"{provider.title} app: app ID",
                    f"The ID {provider.title} gives DCS's app, which its sign-in page takes in place of the client ID "
                    f"(ADR-0137). Empty: {provider.title} sources wait"
                    + (f" for {provider.title} to approve the app." if provider.vendor_approval else "."),
                    "string",
                    "",
                    max_length=300,
                    optional=True,
                    used_from="P4",
                    guarded=True,
                )
            )
    return settings


def egress_addresses_key(region: str) -> str:
    return f"wheels.egress_addresses_{region.replace('-', '_')}"


def egress_addresses() -> list[SettingDef]:
    """Wheels: the addresses DCS connects from, per region (ADR-0166), for an owner's firewall. An address listed here
    is let in to clients' databases, so it is a staff admin's to list, as a secret is."""
    return [
        SettingDef(
            egress_addresses_key(code),
            "wheels",
            f"DCS's addresses: {name}",
            f"The fixed public addresses DCS's workers in {name} ({code}) connect from, one per line: the region's NAT "
            "gateways' Elastic IPs. S-04 asks owners to let exactly these in, so list one only while it is DCS's. "
            "Empty: S-04 says DCS has no fixed address there, and that a database must not be opened to everyone for "
            "it.",
            "networks",
            (),
            optional=True,
            used_from="P5",
            guarded=True,
        )
        for code, name, _status, _sort in REGIONS
    ]


GOOGLE_PICKER_API_KEY = "electricals.google_picker_api_key"
GOOGLE_PICKER_APP_ID = "electricals.google_picker_app_id"


def drive_pickers() -> list[SettingDef]:
    """Electricals: what Google Picker needs beside the Google app's client ID (ADR-0148): a browser API key, which
    Google lets only the web app's address use, and the app's Cloud project number. Neither is a secret (the browser
    holds both), but which app owners pick through is a staff admin's choice."""
    return [
        SettingDef(
            GOOGLE_PICKER_API_KEY,
            "electricals",
            "Google Picker: API key",
            "A browser API key of DCS's Google project, restricted to the Picker API and the web app's address. Empty: "
            "Google Drive files cannot be picked (ADR-0148).",
            "string",
            "",
            max_length=200,
            optional=True,
            used_from="P4",
            guarded=True,
        ),
        SettingDef(
            GOOGLE_PICKER_APP_ID,
            "electricals",
            "Google Picker: app ID",
            "The project number of DCS's Google Cloud project, which Google Picker names as the app files are opened "
            "with, so the drive.file grant is the app's. Empty: Google Drive files cannot be picked.",
            "string",
            "",
            max_length=40,
            optional=True,
            used_from="P4",
            guarded=True,
        ),
    ]


CATALOG: Final[tuple[SettingDef, ...]] = (
    # ---- Chassis: global limits
    SettingDef(
        "chassis.max_orgs_per_user",
        "chassis",
        "Organisations per user",
        "How many organisations one person may create.",
        "int",
        3,
        env_attr="max_orgs_per_user",
        min=1,
        max=100,
    ),
    SettingDef(
        "chassis.invite_ttl_days",
        "chassis",
        "Invitation lifetime (days)",
        "How long an invitation link stays valid.",
        "int",
        7,
        env_attr="invite_ttl_days",
        min=1,
        max=30,
    ),
    SettingDef(
        "chassis.deprovision_default_pending_days",
        "chassis",
        "Key deletion waiting period (days)",
        "Default waiting period before a deprovisioned tenant's key is destroyed (KMS allows 7-30).",
        "int",
        30,
        env_attr="deprovision_default_pending_days",
        min=7,
        max=30,
    ),
    SettingDef(
        "chassis.tenant_migration_canary_percent",
        "chassis",
        "Tenant schema upgrades: canary share (%)",
        "When a new tenant schema version ships, the control worker first upgrades this share of tenant databases "
        "(at least one). Only when every one of them succeeds does it upgrade the rest; a failure stops the "
        "rollout and shows in Temporal (SPEC §12, TenantMigrateWorkflow).",
        "int",
        5,
        min=1,
        max=100,
        used_from="P1",
    ),
    # ---- Body: what customers see
    SettingDef(
        "body.product_name",
        "body",
        "Product name",
        "Shown in the apps, page titles and e-mails (F6).",
        "string",
        "DCS-PIS",
        max_length=60,
        public=True,
    ),
    SettingDef(
        "body.support_email",
        "body",
        "Support e-mail",
        "Where customers are told to write for help.",
        "email",
        "support@dcs-pis.local",
        public=True,
    ),
    SettingDef(
        "body.terms_url",
        "body",
        "Terms of service URL",
        "Linked from sign-up and the footer. Leave empty to hide.",
        "url",
        "",
        optional=True,
        public=True,
    ),
    SettingDef(
        "body.privacy_url",
        "body",
        "Privacy policy URL",
        "Linked from sign-up and the footer. Leave empty to hide.",
        "url",
        "",
        optional=True,
        public=True,
    ),
    SettingDef(
        "body.dpa_version",
        "body",
        "Data processing agreement version",
        "The DPA owners accept in O-04 (ADR-0038). Change it when the DPA text changes: every organisation's owners "
        "are then asked to review and accept the new version. Files keep flowing under the version each "
        "organisation accepted.",
        "string",
        "2026-12-01",
        max_length=40,
        public=True,
        used_from="P1",
    ),
    SettingDef(
        "body.dpa_url",
        "body",
        "Data processing agreement URL",
        "Where owners read the DPA before accepting it (O-04). Leave empty until the DPA is published.",
        "url",
        "",
        optional=True,
        public=True,
        used_from="P1",
    ),
    # ---- Electricals: e-mail delivery
    SettingDef(
        "electricals.mail_from",
        "electricals",
        "E-mail sender",
        'Sender of every e-mail, as "Name <address>".',
        "string",
        "DCS-PIS <no-reply@dcs-pis.local>",
        env_attr="mail_from",
    ),
    SettingDef(
        "electricals.smtp_host",
        "electricals",
        "SMTP host",
        "Mail server (Amazon SES SMTP endpoint in production).",
        "string",
        "localhost",
        env_attr="smtp_host",
        max_length=253,
    ),
    SettingDef(
        "electricals.smtp_port",
        "electricals",
        "SMTP port",
        "Usually 587 (STARTTLS) in production.",
        "int",
        1025,
        env_attr="smtp_port",
        min=1,
        max=65535,
    ),
    SettingDef(
        "electricals.smtp_username",
        "electricals",
        "SMTP username",
        "Leave empty when the server needs no login.",
        "string",
        "",
        env_attr="smtp_user",
        optional=True,
    ),
    SettingDef(
        "electricals.smtp_password",
        "electricals",
        "SMTP password",
        "Write-only. Stored encrypted; nobody can read it back.",
        "secret",
        None,
        env_attr="smtp_password",
    ),
    SettingDef(
        "electricals.smtp_starttls",
        "electricals",
        "Use STARTTLS",
        "Encrypt the connection to the mail server. Required in production.",
        "bool",
        False,
        env_attr="smtp_tls",
    ),
    # ---- Electricals: tool images
    SettingDef(
        "electricals.tool_signing_key",
        "electricals",
        "Tool signing key",
        "The cosign public key every tool image must be signed with (ECDSA P-256, P-384 or P-521): cosign.pub, "
        "as one line. Each environment has its own; imports are refused while none is set (ADR-0110).",
        "string",
        "",
        env_attr="tool_signing_key",
        max_length=400,
        optional=True,
        used_from="P3",
        guarded=True,  # staff who import tools never choose the key they are checked with
    ),
    # ---- Trims & options: service prices
    SettingDef(
        "trims.concierge_onboarding",
        "trims",
        "Concierge onboarding",
        "Free at the start (F3). Switch to paid to charge the prices below.",
        "enum",
        "free",
        choices=("free", "paid"),
        used_from="P6",
    ),
    SettingDef(
        "trims.concierge_onboarding_price",
        "trims",
        "Concierge onboarding price",
        "One-off price per currency, used only when concierge onboarding is paid.",
        "money",
        {},
        used_from="P6",
    ),
    # ---- Wheels: Floor 1, files in (Phase 1)
    SettingDef(
        "wheels.max_upload_mb",
        "wheels",
        "Largest upload (MB)",
        "Files above this size are refused before any bytes are sent; the customer is pointed to concierge "
        "help. 20480 MB = 20 GB.",
        "int",
        20480,
        min=1,
        max=102400,
        used_from="P1",
    ),
    SettingDef(
        "wheels.max_concurrent_uploads",
        "wheels",
        "Uploads in progress per organisation",
        "How many files one organisation may upload at the same time. Further uploads wait until one finishes.",
        "int",
        5,
        min=1,
        max=50,
        used_from="P1",
    ),
    SettingDef(
        "wheels.max_run_retries",
        "wheels",
        "Retries per file",
        "How many times a customer may run a stored file again after it failed for a passing reason (an error on "
        "our side, the parser stopping). After that the file waits for DCS staff.",
        "int",
        3,
        min=0,
        max=10,
        used_from="P1",
    ),
    SettingDef(
        "wheels.upload_ticket_minutes",
        "wheels",
        "Upload ticket lifetime (minutes)",
        "A browser must start its upload within this time after asking for it. Short lifetimes limit misuse of "
        "a leaked ticket.",
        "int",
        15,
        min=5,
        max=60,
        used_from="P1",
    ),
    SettingDef(
        "wheels.abandoned_upload_hours",
        "wheels",
        "Abandoned upload after (hours)",
        "An upload that started but has not finished for this long stops counting against the per-organisation "
        "limit; the cleanup job marks it expired and deletes its partial data.",
        "int",
        24,
        min=1,
        max=168,
        used_from="P1",
    ),
    SettingDef(
        "wheels.duplicate_upload_policy",
        "wheels",
        "Same file uploaded again",
        "skip: a file identical to one already received (same SHA-256, same organisation) is recorded as a "
        "duplicate and not processed again; the customer can still force it through. ingest: process every copy.",
        "enum",
        "skip",
        choices=("skip", "ingest"),
        used_from="P1",
    ),
    SettingDef(
        "wheels.raw_lock_days",
        "wheels",
        "Received files locked for (days)",
        "Each received file (landing zone) and its Bronze copy is stored under Object Lock in compliance mode for "
        "this many days: nobody, staff and cloud administrators included, can delete or change it before then, "
        "and the period cannot be shortened later. A change applies to files received afterwards. Nothing is "
        "deleted when the lock ends; how long files are kept is decided separately (open question Q7).",
        "int",
        30,
        min=1,
        max=3650,
        used_from="P1",
    ),
    SettingDef(
        "wheels.profile_full_scan_rows",
        "wheels",
        "Profile every row up to (rows)",
        "Each new table gets a profile: per column its likely type, blanks, distinct values, range, most frequent "
        "values, a histogram, what it holds and whether it is personal data; per table its keys, the period it "
        "covers and its links to other tables. Tables up to this many rows are read in full; larger ones are "
        "profiled from their first rows (about this many), and the profile says so. A million rows of 20 columns "
        "take about 40 seconds on two worker threads.",
        "int",
        10_000_000,
        min=10_000,
        max=1_000_000_000,
        used_from="P1",
    ),
    SettingDef(
        "wheels.documents_index_max_chars",
        "wheels",
        "Searchable text per document (characters)",
        "The text of each document (PDF, Word, slides, HTML) is made searchable up to this many characters; the "
        "rest of a longer document stays in its text dataset, and the document is marked as partly indexed. "
        "Twenty million characters is about ten thousand pages.",
        "int",
        20_000_000,
        min=100_000,
        max=500_000_000,
        used_from="P1",
    ),
    SettingDef(
        "wheels.archive_max_depth",
        "wheels",
        "Archives inside archives, levels",
        "How deep archives may sit inside one another (a zip in a zip is two levels; a .tar.gz counts as one). "
        "Deeper nesting stops the whole upload as an archive bomb.",
        "int",
        5,
        min=1,
        max=20,
        used_from="P1",
    ),
    SettingDef(
        "wheels.archive_max_entries",
        "wheels",
        "Entries per archive upload",
        "Most entries (files, folders, links) read from one upload, counting every archive inside it. More stops "
        "the upload as an archive bomb.",
        "int",
        10_000,
        min=1,
        max=1_000_000,
        used_from="P1",
    ),
    SettingDef(
        "wheels.archive_max_expanded_gb",
        "wheels",
        "Expanded archive size (GB)",
        "Most data one upload may expand to, counting every archive inside it. The ingest worker needs this much "
        "free disk while it works through an archive.",
        "int",
        50,
        min=1,
        max=1000,
        used_from="P1",
    ),
    SettingDef(
        "wheels.archive_max_ratio",
        "wheels",
        "Expansion ratio",
        "Most an upload may expand to, as a multiple of its own size (100 = 100:1), counting every archive inside "
        "it. Applies once the expanded data passes 64 MB, so small, very compressible files are never stopped.",
        "int",
        100,
        min=2,
        max=100_000,
        used_from="P1",
    ),
    SettingDef(
        "wheels.email_in_domain",
        "wheels",
        "E-mail-in domain",
        "Domain of every organisation's e-mail-in address (<organisation>.<token>@<domain>). Its MX records must "
        "point at the mail receiver (Amazon SES inbound in production). Changing it changes every address at "
        "once: mail sent to the old domain is refused.",
        "domain",
        "in.dcs.local",
        used_from="P1",
    ),
    SettingDef(
        "wheels.email_in_max_message_mb",
        "wheels",
        "Largest e-mail (MB)",
        "Messages above this size, attachments included, are refused. Amazon SES receives at most 40 MB.",
        "int",
        25,
        min=1,
        max=40,
        used_from="P1",
    ),
    SettingDef(
        "wheels.email_in_messages_per_hour",
        "wheels",
        "E-mails per address per hour",
        "Messages one organisation's address accepts in any hour; more are refused. Received files are locked "
        "for wheels.raw_lock_days and cannot be deleted, so this caps what a leaked address or a compromised "
        "sender can push in.",
        "int",
        100,
        min=1,
        max=10_000,
        used_from="P1",
    ),
    SettingDef(
        "wheels.sftp_host",
        "wheels",
        "SFTP host name",
        "The host name customers connect to for the SFTP drop (shown in the upload centre). It must resolve to the "
        "SFTP gateway; changing it here does not move the gateway.",
        "string",
        "localhost",
        max_length=253,
        used_from="P1",
    ),
    SettingDef(
        "wheels.sftp_port",
        "wheels",
        "SFTP port",
        "The port customers connect to for the SFTP drop (shown in the upload centre).",
        "int",
        2222,
        min=1,
        max=65535,
        used_from="P1",
    ),
    SettingDef(
        "wheels.sftp_host_key",
        "wheels",
        "SFTP host key fingerprint",
        "The SFTP gateway's host key fingerprint (SHA256:...), as it logs it when it starts. Shown to customers so "
        "they can check it the first time they connect. Leave empty to show nothing.",
        "string",
        "",
        max_length=100,
        optional=True,
        used_from="P1",
    ),
    SettingDef(
        "wheels.sftp_files_per_hour",
        "wheels",
        "SFTP files per organisation per hour",
        "Files one organisation's SFTP drop accepts in any hour; more are refused. Received files are locked for "
        "wheels.raw_lock_days and cannot be deleted, so this caps what a stolen key can push in.",
        "int",
        1000,
        min=1,
        max=100_000,
        used_from="P1",
    ),
    SettingDef(
        "wheels.parsers_off",
        "wheels",
        "Parser families switched off",
        "Ticked families read no files: what one of them would read is quarantined with the reason PARSER_DISABLED "
        "(no fallback to a more general parser), received files and files inside archives alike. Customers can run "
        "those files again once the family is back on. Virus scanning is never switched off.",
        "set",
        (),
        choices=PARSER_FAMILIES,
        used_from="P1",
    ),
    SettingDef(
        "wheels.ocr_languages",
        "wheels",
        "OCR languages",
        "Languages Tesseract reads in scanned PDF pages and images. Only languages installed in the parse-docs "
        "image are offered; adding one is an image change.",
        "set",
        OCR_LANGUAGES,
        choices=OCR_LANGUAGES,
        min=1,
        used_from="P1",
    ),
    # ---- API sources' schedules and freshness (P4-T6a, plan D6, ADR-0125)
    SettingDef(
        "wheels.api_sync_minutes",
        "wheels",
        "API source sync interval (minutes)",
        "How often an API source syncs unless its owner chose otherwise (SPEC 5.11: hourly). Each source starts at "
        "its own minute within the interval, so they do not all reach their vendors at once.",
        "int",
        60,
        min=15,
        max=1440,
        used_from="P4",
    ),
    SettingDef(
        "wheels.computer_sync_minutes",
        "wheels",
        "Paired computer sync interval (minutes)",
        "How often a source on a paired computer, such as a Tally company, syncs unless its owner chose otherwise. A "
        "day (1440), or several, is read at night.",
        "int",
        1440,
        min=60,
        max=10080,
        used_from="P5",
    ),
    SettingDef(
        "wheels.folder_sync_minutes",
        "wheels",
        "Folder check interval (minutes)",
        "How often DCS asks a paired computer for the new and changed files of a folder, unless the source's owner "
        "chose otherwise. Looking costs the computer little, so it is not left for the night. A day (1440), or "
        "several, is.",
        "int",
        60,
        min=15,
        max=10080,
        used_from="P5",
    ),
    SettingDef(
        "wheels.folder_files_per_sync",
        "wheels",
        "Files of a folder in one sync",
        "The most files one sync takes from a folder on a paired computer, the oldest first. The rest comes with the "
        "next ones.",
        "int",
        500,
        min=1,
        max=500,
        used_from="P5",
    ),
    SettingDef(
        "wheels.min_sync_minutes",
        "wheels",
        "Shortest sync interval (minutes)",
        "The shortest interval an owner may choose for an API source, and the floor under the default. Until plans "
        "set it per tier (Phase 8), it is one value for every organisation.",
        "int",
        60,
        min=15,
        max=1440,
        used_from="P4",
    ),
    SettingDef(
        "wheels.freshness_factor",
        "wheels",
        "Stale after (intervals)",
        "A scheduled API source is stale when its last sync that landed data is older than this many of its "
        "intervals. Its managers are told once, and S-01 and S-08 show it until a sync lands again.",
        "int",
        2,
        min=1,
        max=48,
        used_from="P4",
    ),
    SettingDef(
        "wheels.max_concurrent_syncs",
        "wheels",
        "Syncs at once per organisation",
        "How many of an organisation's API sources may sync at the same time. A sync asked for beyond it is refused "
        "with a word to try again; a schedule's firing is skipped until its next turn, and webhooks wait. Until plans "
        "set it per tier (Phase 8), it is one value for every organisation.",
        "int",
        2,
        min=1,
        max=20,
        used_from="P4",
    ),
    # ---- Database sources (P5-T2a, ADR-0152, ADR-0154)
    SettingDef(
        "wheels.db_sync_minutes",
        "wheels",
        "Database source sync interval (minutes)",
        "How often a database source syncs unless its owner chose otherwise (SPEC 5.11: every 6 hours). Each source "
        "starts at its own minute within the interval.",
        "int",
        360,
        min=15,
        max=1440,
        used_from="P5",
    ),
    SettingDef(
        "wheels.warehouse_sync_minutes",
        "wheels",
        "Warehouse sync interval (minutes)",
        "How often a warehouse (BigQuery, Snowflake) syncs unless its owner chose otherwise. A warehouse charges its "
        "owner for what DCS asks it, and is usually loaded once a day itself.",
        "int",
        1440,
        min=60,
        max=10_080,
        used_from="P5",
    ),
    SettingDef(
        "wheels.warehouse_max_scan_gib",
        "wheels",
        "BigQuery scan limit per sync (GiB)",
        "The most data one sync's queries may scan in a client's BigQuery project, all its tables together: Google "
        "charges the client by it. Past it a table is read as it lies, which is free, or waits for the next sync.",
        "int",
        10,
        min=1,
        max=1_024,
        used_from="P5",
    ),
    SettingDef(
        "wheels.db_statement_timeout_s",
        "wheels",
        "Database statement timeout (seconds)",
        "The longest one statement of DCS's may run in a client's database. One that takes longer is stopped by the "
        "database, and its table fails alone.",
        "int",
        300,
        min=10,
        max=3600,
        used_from="P5",
    ),
    SettingDef(
        "wheels.db_lock_timeout_s",
        "wheels",
        "Database lock timeout (seconds)",
        "How long DCS waits for a lock in a client's database before it gives up on the table until the next sync.",
        "int",
        10,
        min=1,
        max=120,
        used_from="P5",
    ),
    SettingDef(
        "wheels.ssh_connect_timeout_s",
        "wheels",
        "SSH server timeout (seconds)",
        "How long DCS waits for the SSH server a client's database is reached through to let it in.",
        "int",
        20,
        min=5,
        max=120,
        used_from="P5",
    ),
    SettingDef(
        "wheels.db_page_rows",
        "wheels",
        "Database page size (rows)",
        "The most rows one page of a table holds. Pages are smaller where the rows are large.",
        "int",
        50_000,
        min=1_000,
        max=200_000,
        used_from="P5",
    ),
    SettingDef(
        "wheels.db_max_rows",
        "wheels",
        "Rows per table per sync",
        "The most rows one sync reads of one table. A larger table with a key is read over several syncs, each from "
        "where the last one stopped; one with no key fails until its owner names key columns.",
        "int",
        10_000_000,
        min=10_000,
        max=200_000_000,
        used_from="P5",
    ),
    SettingDef(
        "wheels.db_lookback_minutes",
        "wheels",
        "Database lookback (minutes)",
        "How far before a table's last change time a sync starts, to read transactions that committed late.",
        "int",
        5,
        min=0,
        max=1440,
        used_from="P5",
    ),
    SettingDef(
        "wheels.db_reread_days",
        "wheels",
        "Read tables whole every (days)",
        "How often a table read by its changes is read whole again, for rows whose change time never moved and to "
        "find deleted ones.",
        "int",
        7,
        min=1,
        max=90,
        used_from="P5",
    ),
    SettingDef(
        "wheels.db_max_value_kib",
        "wheels",
        "Largest database value (KiB)",
        "A single value larger than this is left out of its row and counted on the sync.",
        "int",
        1024,
        min=1,
        max=16_384,
        used_from="P5",
    ),
    *egress_addresses(),
    # ---- OAuth tokens (P4-T5c, plan D5, ADR-0123)
    SettingDef(
        "wheels.token_refresh_minutes",
        "wheels",
        "Refresh tokens ahead (minutes)",
        "An OAuth source's access token is refreshed this long before it expires, so a sync never starts with one "
        "about to lapse.",
        "int",
        10,
        min=2,
        max=60,
        used_from="P4",
    ),
    SettingDef(
        "wheels.token_probe_minutes",
        "wheels",
        "Check tokens every (minutes)",
        "How often each OAuth source's token is tried with the vendor's cheapest call. A token the vendor revoked is "
        "found within this time: the source then asks for a new sign-in and its managers are told.",
        "int",
        5,
        min=1,
        max=60,
        used_from="P4",
    ),
    # ---- Webhooks from API sources (P4-T6c, plan D7, ADR-0127)
    SettingDef(
        "wheels.webhook_max_kib",
        "wheels",
        "Largest webhook (KiB)",
        "A vendor's webhook larger than this is refused (413) before it is stored. Razorpay's events are a few KiB.",
        "int",
        1024,
        min=16,
        max=10240,
        used_from="P4",
    ),
    SettingDef(
        "wheels.webhook_batch_seconds",
        "wheels",
        "Webhook batch window (seconds)",
        "A source's webhooks are gathered for this long after the first, then land together as one micro-batch.",
        "int",
        30,
        min=5,
        max=600,
        used_from="P4",
    ),
    SettingDef(
        "wheels.webhooks_per_minute",
        "wheels",
        "Webhooks per source per minute",
        "More than this in a minute for one source are refused (429), and the vendor sends them again later. A "
        "source's next sync reads whatever was missed.",
        "int",
        600,
        min=10,
        max=60000,
        used_from="P4",
    ),
    # ---- The Bridge (P5-T3b, ADR-0158)
    SettingDef(
        "wheels.bridge_pairing_minutes",
        "wheels",
        "Bridge pairing code life (minutes)",
        "How long a pairing code from the Bridge page works. Each code pairs one computer.",
        "int",
        15,
        min=5,
        max=60,
        used_from="P5",
    ),
    SettingDef(
        "wheels.bridge_offline_minutes",
        "wheels",
        "Bridge offline after (minutes)",
        "A paired computer that DCS has not heard for this long is shown as offline.",
        "int",
        3,
        min=2,
        max=60,
        used_from="P5",
    ),
    SettingDef(
        "wheels.bridge_offline_notify_hours",
        "wheels",
        "Tell people a Bridge is offline after (hours)",
        "The people who manage sources are told once when a paired computer has been offline for this long, and again "
        "only after it has been back.",
        "int",
        24,
        min=1,
        max=720,
        used_from="P5",
    ),
    SettingDef(
        "wheels.bridge_pairing_tries",
        "wheels",
        "Bridge pairing tries (an hour)",
        "How many pairing codes one internet address may try in an hour. A code that works is not counted.",
        "int",
        10,
        min=3,
        max=100,
        used_from="P5",
    ),
    SettingDef(
        "wheels.bridge_certificate_days",
        "wheels",
        "Bridge certificate life (days)",
        "How long the certificate of a paired computer lasts. The computer renews it by itself; one that stays off for "
        "longer is paired again.",
        "int",
        30,
        min=7,
        max=180,
        used_from="P5",
    ),
    SettingDef(
        "wheels.bridge_cpu_percent",
        "wheels",
        "Bridge processor limit (%)",
        "The most of a paired Windows computer's processor the Bridge uses. On Linux systemd holds it to 20%, which "
        "the machine's administrator can change.",
        "int",
        20,
        min=5,
        max=100,
        used_from="P5",
    ),
    SettingDef(
        "wheels.bridge_spool_max_mib",
        "wheels",
        "Bridge disk limit (MiB)",
        "The most disk space the Bridge uses for data that waits to be sent, such as while the internet is down. It "
        "never takes the last GiB of a disk.",
        "int",
        2048,
        min=256,
        max=102400,
        used_from="P5",
    ),
    SettingDef(
        "wheels.bridge_business_days",
        "wheels",
        "Bridge business days",
        "Days with business hours, in each organisation's time zone. Heavy reads wait until those hours are over, "
        "unless the owner asks for them now. No days: nothing waits.",
        "set",
        ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday"),
        choices=("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"),
        used_from="P5",
    ),
    SettingDef(
        "wheels.bridge_business_start_hour",
        "wheels",
        "Bridge business hours begin (hour)",
        "The hour of the day business hours begin, from 0 to 23.",
        "int",
        9,
        min=0,
        max=23,
        used_from="P5",
    ),
    SettingDef(
        "wheels.bridge_business_end_hour",
        "wheels",
        "Bridge business hours end (hour)",
        "The hour of the day business hours end, from 1 to 24. An hour before the beginning is the next morning's; the "
        "same hour means no business hours.",
        "int",
        19,
        min=1,
        max=24,
        used_from="P5",
    ),
    SettingDef(
        "wheels.bridge_night_start_hour",
        "wheels",
        "Bridge night begins (hour)",
        "Daily syncs of paired computers are spread over the night, in each organisation's time zone. The hour it "
        "begins, from 0 to 23.",
        "int",
        1,
        min=0,
        max=23,
        used_from="P5",
    ),
    SettingDef(
        "wheels.bridge_night_end_hour",
        "wheels",
        "Bridge night ends (hour)",
        "The hour the night ends, from 1 to 24. An hour before the beginning is the next morning's; the same hour "
        "means the whole day.",
        "int",
        5,
        min=1,
        max=24,
        used_from="P5",
    ),
    SettingDef(
        "wheels.bridge_hold_hours",
        "wheels",
        "Hold a Bridge sync for business hours (hours)",
        "How long a daily sync waits for business hours to be over. A computer that was off at night is then read in "
        "the day, as gently. A source its owner syncs more often than once a day never waits for them.",
        "int",
        4,
        min=0,
        max=72,
        used_from="P5",
    ),
    SettingDef(
        "wheels.bridge_job_wait_hours",
        "wheels",
        "Wait for a Bridge computer (hours)",
        "How long a sync waits for a paired computer that is off or busy. After that the sync ends and says why; the "
        "next one asks again. Less than a day, so that the next night's sync finds the way free.",
        "int",
        22,
        min=1,
        max=72,
        used_from="P5",
    ),
    SettingDef(
        "wheels.bridge_job_run_hours",
        "wheels",
        "Bridge read time limit (hours)",
        "How long a paired computer may take for one read, business hours and interruptions included, on top of the "
        "time a sync waits for it.",
        "int",
        24,
        min=1,
        max=168,
        used_from="P5",
    ),
    SettingDef(
        "wheels.bridge_job_max_gib",
        "wheels",
        "Largest Bridge read (GiB)",
        "The most data one read of a paired computer may bring. A larger one is stopped.",
        "int",
        20,
        min=1,
        max=500,
        used_from="P5",
    ),
    SettingDef(
        "wheels.bridge_job_days",
        "wheels",
        "Keep Bridge jobs for (days)",
        "How long DCS keeps the record of what it asked a paired computer for and how that ended. The data itself is "
        "kept with its dataset.",
        "int",
        30,
        min=7,
        max=365,
        used_from="P5",
    ),
    # ---- Updates of the Bridge (P5-T4c, ADR-0169). How far each release goes is staff data on M-06, not a setting.
    SettingDef(
        "wheels.bridge_update_start_hour",
        "wheels",
        "Bridge updates begin (hour)",
        "Paired computers change over to a new release of the Bridge between two hours of the day, every day, in each "
        "organisation's time zone, while no read is running. The hour that begins, from 0 to 23.",
        "int",
        5,
        min=0,
        max=23,
        used_from="P5",
    ),
    SettingDef(
        "wheels.bridge_update_end_hour",
        "wheels",
        "Bridge updates end (hour)",
        "The hour changing over ends, from 1 to 24. An hour before the beginning is the next morning's; the same hour "
        "means any time of the day: use it for an urgent release.",
        "int",
        8,
        min=1,
        max=24,
        used_from="P5",
    ),
    SettingDef(
        "wheels.bridge_update_trial_minutes",
        "wheels",
        "Take a Bridge update back after (minutes)",
        "How long a new release has to connect to DCS on a computer. After that the release before it runs again there "
        "by itself.",
        "int",
        15,
        min=5,
        max=240,
        used_from="P5",
    ),
    SettingDef(
        "wheels.bridge_update_patience_days",
        "wheels",
        "Wait for the Bridge's update hours (days)",
        "A computer that is always off during the update hours changes over after this many days, whenever no read is "
        "running.",
        "int",
        3,
        min=0,
        max=30,
        used_from="P5",
    ),
    SettingDef(
        "wheels.bridge_downloads_url",
        "wheels",
        "Bridge downloads address",
        "Where the installers and programs of the Bridge's releases are served: the folder that "
        "scripts/bridge_release.py writes. The Bridge page links here. Agents fetch updates from the address built "
        "into them, which this does not change.",
        "url",
        "https://downloads.dcs-pis.app/bridge/",
        used_from="P5",
        guarded=True,  # where owners fetch the program that reads their books
    ),
    SettingDef(
        "wheels.tally_window_days",
        "wheels",
        "Read Tally back for (days)",
        "Every sync of a Tally company reads the vouchers of this many days again, and every master. Tally says only "
        "that something changed, not what.",
        "int",
        60,
        min=1,
        max=366,
        used_from="P5",
    ),
    SettingDef(
        "wheels.tally_whole_days",
        "wheels",
        "Read whole years of Tally every (days)",
        "How often a Tally company's current and previous financial years are read again, for vouchers dated back or "
        "changed long after their day. Nothing is read when the company has not changed since the last time.",
        "int",
        7,
        min=1,
        max=90,
        used_from="P5",
    ),
    SettingDef(
        "wheels.tally_months_per_export",
        "wheels",
        "Months in one Tally export",
        "Tally's window stands still while it makes an export. More months in one make a first read shorter, and "
        "each pause longer for the person who works in Tally.",
        "int",
        1,
        min=1,
        max=12,
        used_from="P5",
    ),
    SettingDef(
        "wheels.catalog_match_percent",
        "wheels",
        "Catalog match score (%)",
        "How close a tool name typed in onboarding must be to a catalog entry's name (trigram similarity) to be "
        'offered as "Did you mean ...?". Below it, the model is asked when tool-name normalisation is on (Fuel '
        "lines). A suggestion always waits for the owner to confirm it; only a name typed exactly is taken as is.",
        "int",
        60,
        min=30,
        max=100,
        used_from="P4",
    ),
    # ---- Fuel lines: LLM-assisted mapping (F2, ADR-0048: one plainly billed model on Amazon Bedrock, in-region)
    SettingDef(
        "fuel_lines.llm_enabled",
        "fuel_lines",
        "LLM calls",
        "Off: no organisation's data reaches a model. Mapping then uses templates and rules only, and datasets they "
        "cannot map go to review. Each organisation's own choice (consent: masked, off or self-hosted only) applies "
        "on top of this.",
        "bool",
        True,
        used_from="P2",
    ),
    SettingDef(
        "fuel_lines.mapping_model",
        "fuel_lines",
        "Mapping model (Amazon Bedrock)",
        "The model that proposes field mappings, the same in every region. Only a model that runs inside every "
        "active region is accepted (never a cross-region route), so a tenant's data stays in its region. GLM 5 is "
        "the default until the mapping benchmark shows a cheaper one meets the same targets.",
        "enum",
        DEFAULT_MAPPING_MODEL,
        choices=tuple(m.id for m in MAPPING_MODELS),
        used_from="P2",
    ),
    SettingDef(
        "fuel_lines.llm_prices",
        "fuel_lines",
        "Model prices (US$ per million tokens)",
        "What each model costs per million input (in) and output (out) tokens in each region: the AWS Price List's "
        "on-demand rates. Each call's cost is computed from this table when it is made and stored with it; change "
        "the table when AWS changes its prices. Costs already recorded stay as they were.",
        "rates",
        DEFAULT_PRICES,
        choices=PRICE_KEYS,
        used_from="P2",
    ),
    SettingDef(
        "fuel_lines.tool_normalisation",
        "fuel_lines",
        "Tool-name normalisation",
        "On: a tool name in onboarding that no catalog entry matches closely enough is shown to the model with the "
        '20 closest entries, and its pick is offered as "Did you mean ...?" for the owner to confirm. Only the '
        "typed name and catalog names reach the model; an organisation with LLM processing off is never asked. "
        "Off: the trigram match alone.",
        "bool",
        True,
        used_from="P4",
    ),
    # ---- Fuel lines: deciding a mapping (mapping worker, ADR-0049, ADR-0050)
    SettingDef(
        "fuel_lines.auto_accept",
        "fuel_lines",
        "Auto-accept confident mappings",
        "On: a proposed mapping whose dry run passes and whose confidence reaches the threshold below is accepted "
        "and loaded without waiting for a person. Off: every proposal waits in the Mapping Workbench.",
        "bool",
        True,
        used_from="P2",
    ),
    SettingDef(
        "fuel_lines.auto_accept_percent",
        "fuel_lines",
        "Auto-accept threshold (%)",
        "The confidence a proposed mapping needs to be accepted without review (tau_auto). Its confidence is its "
        "weakest part: the entity, the key or any one field. The entity's confidence is measured on the test corpus "
        "(how often it was right); a field or key that only the model proposed stays at 85 %, so keep this above 85 "
        "to have a person check those.",
        "int",
        90,
        min=50,
        max=100,
        used_from="P2",
    ),
    SettingDef(
        "fuel_lines.dry_run_sample_rows",
        "fuel_lines",
        "Dry-run sample rows",
        "Before a mapping is accepted it is run over this many of the dataset's first rows (the dry run). More rows "
        "find more problems and take longer; the Mapping Workbench's live preview uses the same sample.",
        "int",
        1000,
        min=100,
        max=10000,
        used_from="P2",
    ),
    SettingDef(
        "fuel_lines.dry_run_pass_percent",
        "fuel_lines",
        "Dry-run pass mark (%)",
        "The dry run passes when at least this share of each typed field's values parse (dates, numbers, codes), of "
        "the rows load and of each amount total loads, every row has a source key of its own, and no row is the "
        "total of the others. A mapping that fails waits for review, whatever its confidence.",
        "int",
        98,
        min=50,
        max=100,
        used_from="P2",
    ),
    SettingDef(
        "fuel_lines.mapping_memory",
        "fuel_lines",
        "Remember accepted mappings",
        "On: when a person accepts a mapping, each field taken from one column is remembered for the organisation: "
        "the column's name, type, semantic type and value-free statistics (no values), the field it became and the "
        "column's embedding. A later column with nearly the same name is then matched to the same field. Off: "
        "nothing new is remembered and nothing remembered is used; what is already remembered stays until the "
        "organisation is removed.",
        "bool",
        True,
        used_from="P2",
    ),
    SettingDef(
        "fuel_lines.mapping_memory_shared_orgs",
        "fuel_lines",
        "Learn from other organisations when at least",
        "Mapping Memory is shared as metadata only: an organisation's mapping counts a field other organisations "
        "accepted for a column with nearly the same name, when at least this many of them did. It learns which "
        "field, never another organisation's column names or who they are. A higher number lets fewer, better "
        "agreed fields through; 1 counts as 2, so nothing is learned from a single organisation. 0: organisations "
        "learn from their own mappings only.",
        "int",
        3,
        min=0,
        max=1000,
        used_from="P2",
    ),
    SettingDef(
        "fuel_lines.llm_monthly_budget_usd",
        "fuel_lines",
        "Monthly LLM budget per organisation (US$)",
        "The most one organisation's model calls may cost in a calendar month (UTC), as metered. Once it is spent the "
        "model is not asked: new mappings use the rule draft and wait for review. Answers from the cache cost "
        "nothing and are still used. 0 stops model calls.",
        "int",
        25,
        min=0,
        max=100_000,
        used_from="P2",
    ),
    SettingDef(
        "fuel_lines.llm_cache_days",
        "fuel_lines",
        "Reuse model answers for (days)",
        "How long a model's answer is reused when the same organisation sends the same prompt to the same model "
        "(masked values included). Only the answer and a hash of the prompt are kept. 0 turns the cache off.",
        "int",
        30,
        min=0,
        max=365,
        used_from="P2",
    ),
    SettingDef(
        "fuel_lines.prompt_sample_values",
        "fuel_lines",
        "Sample values per column in mapping prompts",
        "How many of a column's most frequent values the mapping model sees. They are masked first: personal data "
        "becomes tokens made with the organisation's own key, and sensitive columns (PAN, Aadhaar, bank accounts) "
        "show none. 0 sends column names and statistics only.",
        "int",
        20,
        min=0,
        max=20,
        used_from="P2",
    ),
    # ---- Fuel lines: loading accepted mappings into core (transform worker, ADR-0046, ADR-0047)
    SettingDef(
        "fuel_lines.transform_threads",
        "fuel_lines",
        "Transform threads per load",
        "DuckDB threads one load uses to read a dataset's Bronze parts and shape its rows. A transform worker runs "
        "one load at a time; keep this at or below the worker's CPUs.",
        "int",
        2,
        min=1,
        max=32,
        used_from="P2",
    ),
    SettingDef(
        "fuel_lines.transform_memory_mb",
        "fuel_lines",
        "Transform memory per load (MB)",
        "Memory DuckDB may use for one load before it spills to the worker's disk. Keep it well below the worker's "
        "memory limit: the rows being written to the tenant database need room too.",
        "int",
        1024,
        min=256,
        max=65_536,
        used_from="P2",
    ),
    SettingDef(
        "fuel_lines.transform_batch_rows",
        "fuel_lines",
        "Rows per copy into the tenant database",
        "Shaped rows are copied into the tenant database in batches of this many. Larger batches load faster and "
        "hold more rows in the worker's memory at once.",
        "int",
        10_000,
        min=100,
        max=1_000_000,
        used_from="P2",
    ),
    SettingDef(
        "fuel_lines.transform_max_bronze_mb",
        "fuel_lines",
        "Largest dataset a load downloads (MB)",
        "A load copies the dataset's Bronze Parquet to the worker's disk first. A dataset larger than this is "
        "refused (the reason is shown on the load) instead of filling the disk; raise it together with the "
        "worker's disk.",
        "int",
        4096,
        min=1,
        max=1_048_576,
        used_from="P2",
    ),
    # ---- Engine bay: what one tool run may use (tool runner, P3-T7b2, ADR-0088). The sandbox launcher's own
    # ceilings (DCS_LAUNCHER_*, ADR-0086) sit above these; a cap set higher than its ceiling makes runs refused.
    SettingDef(
        "engine_bay.max_cpu_millis",
        "engine_bay",
        "Most CPU a run may ask for (thousandths of a CPU)",
        "A tool's manifest says how much CPU one run needs (compute.cpu: 500m is 500). A run whose manifest asks for "
        "more than this is refused, never given less: a tool short of what it asked for fails in ways nobody can "
        "read. 2000 is two CPUs.",
        "int",
        2000,
        min=100,
        max=64000,
        used_from="P3",
    ),
    SettingDef(
        "engine_bay.max_memory_mib",
        "engine_bay",
        "Most memory a run may ask for (MiB)",
        "A run whose manifest asks for more memory than this (compute.memory) is refused. The sandbox kills a tool "
        "that uses more than it asked for.",
        "int",
        4096,
        min=128,
        max=262144,
        used_from="P3",
    ),
    SettingDef(
        "engine_bay.max_timeout_s",
        "engine_bay",
        "Longest a run may take (seconds)",
        "A run whose manifest asks for more time than this (compute.timeout_s) is refused. A tool still running at "
        "its own timeout is stopped and the run ends as timed out.",
        "int",
        900,
        min=10,
        max=21600,
        used_from="P3",
    ),
    SettingDef(
        "engine_bay.out_mib",
        "engine_bay",
        "Output space per run (MiB)",
        "The room a run has for its result and artifacts (/dcs/out). Writing more fails inside the sandbox, and the "
        "runner reads no more than this back.",
        "int",
        200,
        min=1,
        max=4096,
        used_from="P3",
    ),
    SettingDef(
        "engine_bay.max_retries",
        "engine_bay",
        "Most retries of a failed run",
        "A tool's manifest says how often a failed run is tried again (compute.retries); this caps it. Only failures "
        "another try may fix are retried: never a run that needs more data, had invalid parameters, ran out of "
        "time or memory, or broke the result contract.",
        "int",
        2,
        min=0,
        max=5,
        used_from="P3",
    ),
    SettingDef(
        "engine_bay.log_lines",
        "engine_bay",
        "Log lines kept per run attempt",
        "The log lines a tool prints are kept for the organisation's admins to read with the run, up to this many per "
        "attempt; later ones are counted, not kept. 0 keeps none.",
        "int",
        500,
        min=0,
        max=5000,
        used_from="P3",
    ),
    SettingDef(
        "engine_bay.sandbox_minutes_month",
        "engine_bay",
        "Sandbox minutes per organisation per month",
        "How long an organisation's tool runs may use sandboxes in a calendar month (UTC), counted from the time each "
        "attempt ran. Once it is used up, new runs are refused until the month ends (a run already going finishes); "
        "the people who manage the organisation's tools are told at 80% and when it is used up. Until P8 brings "
        "plans, every organisation has this quota. 0 refuses every run.",
        "int",
        3000,
        min=0,
        max=1_000_000,
        used_from="P3",
    ),
    SettingDef(
        "engine_bay.run_file_days",
        "engine_bay",
        "Keep run files (days)",
        "A tool run's files (its tables and downloads) are deleted this many days after the run wrote them, once a "
        "day. The run, its insights and figures stay; only the copy of each file goes.",
        "int",
        365,
        min=1,
        max=3650,
        used_from="P4",
    ),
    # ---- Engine bay: the assessment (SPEC §7.3, P3-T5b, ADR-0091, ADR-0092).
    SettingDef(
        "engine_bay.relevant_percent",
        "engine_bay",
        "Relevance a tool needs to be offered (%)",
        "A tool's relevance to a business is its manifest's base plus the weights of the factors that hold for it "
        "(tau_relevant). Below this, the tool is not offered at all, whatever data the business has.",
        "int",
        35,
        min=0,
        max=100,
        used_from="P3",
    ),
    SettingDef(
        "engine_bay.primary_percent",
        "engine_bay",
        "Relevance a primary tool needs (%)",
        "A tool the business's data unlocks is a primary candidate when its manifest allows it, it is core for the "
        "business's industry and its relevance reaches this (tau_primary); otherwise it is an add-on. Keep it at or "
        "above the relevance a tool needs to be offered.",
        "int",
        70,
        min=0,
        max=100,
        used_from="P3",
    ),
    SettingDef(
        "engine_bay.primary_tool_cap",
        "engine_bay",
        "Primary tools included in the plan",
        "How many primary tools the stub plan includes until plans and billing arrive (P8). The most relevant "
        "candidates are primary; the rest are offered as add-ons.",
        "int",
        5,
        min=0,
        max=50,
        used_from="P3",
    ),
    # ---- Engine bay: the toolkit (SPEC §7.4, P3-T6, ADR-0093).
    SettingDef(
        "engine_bay.addons_free",
        "engine_bay",
        "Add-ons are free",
        "Until P8 brings billing, nobody can buy an add-on. On: secondary tools can be activated at no charge. Off: "
        "only primary tools can be activated. When not set, it is on in local and CI and off in staging and prod.",
        "bool",
        False,
        env_attr="addons_free",
        used_from="P3",
    ),
    SettingDef(
        "engine_bay.entitlement_cache_s",
        "engine_bay",
        "Entitlement cache (seconds)",
        "How long a decision on whether an organisation may run a tool version is kept in Redis (P3-T6b, ADR-0094). "
        "A change to an organisation's toolkit takes effect at once whatever this says; 0 reads the toolkit for "
        "every run.",
        "int",
        60,
        min=0,
        max=600,
        used_from="P3",
    ),
    *oauth_apps(),
    *drive_pickers(),
)

SETTINGS_BY_KEY: Final[dict[str, SettingDef]] = {d.key: d for d in CATALOG}

# Extra checks that need more than the type (key → validator taking the type-checked value).
EXTRA_CHECKS: Final[dict[str, Any]] = {
    "electricals.mail_from": _mail_from,
    "electricals.tool_signing_key": _signing_key,
    "wheels.bridge_downloads_url": _folder_url,
}


def validate(key: str, value: Any) -> Any:
    definition = SETTINGS_BY_KEY[key]
    clean = definition.validate(value)
    extra = EXTRA_CHECKS.get(key)
    return extra(clean) if extra else clean


@dataclass(frozen=True)
class DeploymentValue:
    """A value the panel cannot change because the panel itself depends on it (ADR-0011 §3)."""

    label: str
    attr: str
    reveal: bool


DEPLOYMENT_OWNED: Final[tuple[DeploymentValue, ...]] = (
    DeploymentValue("Environment", "env", True),
    DeploymentValue("Control database URL", "control_db_url", False),
    DeploymentValue("Tenant cluster admin URL", "tenant_admin_url", False),
    DeploymentValue("Key service", "key_service", True),
    DeploymentValue("Local master key", "local_master_key", False),
    DeploymentValue("Customer identity issuer", "oidc_issuer", True),
    DeploymentValue("Staff identity issuer", "staff_oidc_issuer", True),
    DeploymentValue("Keycloak admin client secret", "keycloak_admin_client_secret", False),
    DeploymentValue("Redis", "redis_url", False),
    DeploymentValue("Temporal", "temporal_host", True),
    DeploymentValue("Object store endpoint", "s3_endpoint", True),
    DeploymentValue("Object store bucket", "s3_bucket", True),
    DeploymentValue("Object store credentials", "s3_secret_key", False),
    # The bucket's Object Lock is infrastructure; staging/prod refuse to start without compliance (ADR-0016).
    DeploymentValue("Object Lock on landing and Bronze", "object_lock_mode", True),
    DeploymentValue("Customer web address", "web_base_url", True),
    DeploymentValue("Upload server address (tusd)", "tus_public_url", True),
    DeploymentValue("Upload hook secret", "tus_hook_secret", False),
    # Virus scanning is a security floor, never a switch (Phase 1 plan §2). The segment size is tied to clamd's
    # StreamMaxLength in infra/clamav/clamd.env, so it changes with the scanner deployment, not in the panel.
    DeploymentValue("Virus scanner host (clamd)", "clamav_host", True),
    DeploymentValue("Virus scanner port", "clamav_port", True),
    DeploymentValue("Virus scan segment (MiB)", "clamav_segment_mb", True),
    DeploymentValue("Virus scan reply timeout (s)", "clamav_timeout_s", True),
    DeploymentValue("Ingest worker concurrent activities", "ingest_max_concurrent_activities", True),
    # The sandbox's limits size its container (ADR-0013 §1), so parse-worker's side changes with it.
    DeploymentValue("Parse sandbox socket", "parse_sandbox_socket", True),
    DeploymentValue("Parse job timeout (s)", "parse_timeout_s", True),
    # Who answers the Model Gateway is the deployment's: its credentials and network (ADR-0050, ADR-0056). The model,
    # its prices and the platform switch are panel settings (fuel_lines.*).
    DeploymentValue("Model provider", "llm_provider", True),
    DeploymentValue("Model endpoint (OpenAI-compatible)", "llm_base_url", True),
    DeploymentValue("Regions the model endpoint may serve", "llm_endpoint_regions", True),
    DeploymentValue("Model endpoint key", "llm_api_key", False),
    DeploymentValue("Model endpoint run by DCS", "llm_self_hosted", True),
    # Where tool images come from is the deployment's: its registry and network (ADR-0085).
    DeploymentValue("Tool registry (OCI)", "tool_registry_url", True),
    # The sandbox's ceilings are the launcher's (DCS_LAUNCHER_*, ADR-0086), above the Engine bay's caps; the login
    # that makes run logins is a cluster role (ADR-0087).
    DeploymentValue("Sandbox launcher socket", "launcher_socket", True),
    DeploymentValue("Run login maker password (dcs_engine_runs)", "engine_runs_password", False),
    # Whose releases of the Bridge staff may roll out: the public halves the agents carry too. The private one is KMS's
    # (ADR-0169).
    DeploymentValue("Bridge release keys (public)", "bridge_update_keys", True),
    # Hosts a connector may reach at a private address: the vendor simulator, dev and CI only (ADR-0117).
    DeploymentValue("Vendor hosts at private addresses (simulator)", "acquire_private_hosts", True),
    DeploymentValue("Acquire worker transit key (public)", "acquire_transit_public_key", True),
    DeploymentValue("Acquire worker transit key (private)", "acquire_transit_private_key", False),
    # Registered with every vendor's app, so they change with the deployment's address, never in the panel (ADR-0122).
    DeploymentValue(
        "OAuth callback address (empty: web address + /oauth/callback)", "oauth_callback_url", True
    ),
    DeploymentValue("OAuth state signing key", "oauth_state_secret", False),
    # The vendor simulator stands in for every vendor in dev and CI; staging and prod refuse it (ADR-0122 §8).
    DeploymentValue("Vendor simulator (services)", "vendor_simulator_url", True),
    DeploymentValue("Vendor simulator (browser)", "vendor_simulator_public_url", True),
)

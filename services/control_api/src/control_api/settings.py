from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr, model_validator

from dcs_common.auth import IssuerConfig
from dcs_common.settings import DcsSettings


class ControlSettings(DcsSettings):
    service_name: str = "control-api"

    # --- databases
    # Full URLs (with passwords) come from the environment only; see .env.example.
    control_db_url: SecretStr = Field(
        default=SecretStr("postgresql+asyncpg://dcs_control_app@localhost:5432/dcs_control")
    )
    # Cluster admin used only by bootstrap and provisioning (CREATE DATABASE / ROLE / EXTENSION).
    tenant_admin_url: SecretStr = Field(default=SecretStr("postgresql://postgres@localhost:5432/postgres"))
    tenant_cluster: str = "local"
    tenant_db_host: str = "localhost"
    tenant_db_port: int = 5432

    # --- identity
    oidc_issuer: str = "http://keycloak.localhost:8080/realms/dcs"
    oidc_audience: str = "dcs-api"
    oidc_jwks_url: str | None = None
    staff_oidc_issuer: str = "http://keycloak.localhost:8080/realms/dcs-staff"
    staff_oidc_audience: str = "dcs-admin-api"
    staff_oidc_jwks_url: str | None = None
    require_verified_email: bool = True
    keycloak_admin_enabled: bool = False
    keycloak_base_url: str = "http://keycloak.localhost:8080"
    keycloak_realm: str = "dcs"
    keycloak_admin_client_id: str = "dcs-control-api"
    keycloak_admin_client_secret: SecretStr = SecretStr("")

    # --- keys
    key_service: Literal["local", "aws"] = "local"
    local_master_key: SecretStr = SecretStr("")
    local_key_dir: str = "./infra/local/keys"
    aws_region: str = "ap-south-1"

    # --- object store
    s3_endpoint: str | None = "http://localhost:9000"
    s3_bucket: str = "dcs-data-local"
    s3_access_key: SecretStr = SecretStr("")
    s3_secret_key: SecretStr = SecretStr("")
    s3_sse: Literal["none", "aws:kms"] = "none"
    # ADR-0016: landing and Bronze objects are written under compliance-mode Object Lock; the period is the panel
    # setting wheels.raw_lock_days. Required in staging/prod; local compose turns it on as well.
    object_lock_mode: Literal["none", "compliance"] = "none"

    # --- file uploads (Phase 1, ADR-0014): tusd writes to the staging prefix; its hooks call /internal/tus/hooks
    tus_public_url: str = "http://localhost:1080/v1/tus/"
    tus_hook_secret: SecretStr = SecretStr("")
    s3_staging_prefix: str = "staging/"
    # --- e-mail-in (P1-T9a, ADR-0036): the mail adapter (services/mail_in) calls /internal/mail/* with this key.
    # Its own key, not tusd's: each machine caller can be revoked alone. Empty switches the routes off.
    mail_hook_secret: SecretStr = SecretStr("")
    # --- SFTP drop (P1-T9b, ADR-0037): the SFTP gateway (services/sftp_gateway) calls /internal/sftp/* with this key.
    sftp_hook_secret: SecretStr = SecretStr("")

    # --- virus scanning (Phase 1, ADR-0015): always on. clamd's own limits live in infra/clamav/clamd.env; a file
    # larger than one segment is scanned as overlapping segments, so a segment (+1 MiB overlap) must stay below
    # clamd's StreamMaxLength.
    clamav_host: str = "localhost"
    clamav_port: int = 3310
    clamav_segment_mb: int = Field(default=512, ge=1, le=3800)
    clamav_timeout_s: float = Field(default=300.0, gt=0)

    # --- ingest worker sizing (each running scan spools up to one segment on the clamd host)
    ingest_max_concurrent_activities: int = Field(default=8, ge=1, le=100)

    # --- dataset profiles (P1-T11b, ADR-0021): DuckDB on the control worker, over local copies of Bronze parts.
    # Sizing of the worker container, not a product choice; how many rows are read is the panel setting
    # wheels.profile_full_scan_rows. The temp directory needs room for the parts read (empty: the system default).
    profile_threads: int = Field(default=2, ge=1, le=64)
    profile_memory_mb: int = Field(default=1024, ge=128, le=262144)
    profile_temp_dir: str = ""

    # --- parse sandbox (ADR-0013): parse-worker's end of the Unix socket. The client's timeout covers streaming
    # the file in, the job (the sandbox's own DCS_SANDBOX_JOB_TIMEOUT_S, 3600 s in compose) and the parts back.
    parse_sandbox_socket: str = "/run/dcs-parse/sandbox.sock"
    parse_timeout_s: int = Field(default=4200, ge=60, le=8 * 3600)

    # --- mapping worker (P2-T6a2, ADR-0050): which provider answers the Model Gateway. "fake" answers with the rule
    # draft (dev and CI, no model and no cost); "bedrock" calls the panel's mapping model in the org's region. A
    # deployment choice (credentials, network), not a product one: the model, its prices and the platform switch are
    # panel settings (fuel_lines.*).
    llm_provider: Literal["fake", "bedrock", "openai_compatible"] = "fake"
    # "openai_compatible" (ADR-0056): where the endpoint is (https), the regions whose data may go there (a JSON
    # list), its key, and whether DCS runs it (only then may a self_hosted_only organisation use it). Like Bedrock's
    # AWS credentials, these describe the deployment; the worker reads no sealed panel secret (ADR-0050).
    llm_base_url: str = ""
    llm_endpoint_regions: list[str] = Field(default_factory=list)
    llm_api_key: SecretStr | None = None
    llm_self_hosted: bool = False

    # --- tool registry (P3-T2a, ADR-0085): the OCI registry tools are imported from, by digest. Dev and CI run the
    # CNCF Distribution registry in compose (127.0.0.1:5000); staging and production use ECR (P9): https only,
    # which an import checks (tool_registry.registry_client).
    tool_registry_url: str = "http://localhost:5000"
    # The cosign public key every imported image must be signed with (P3-T2b1, ADR-0110): base64 DER or PEM; panel
    # electricals.tool_signing_key. scripts/gen_env.py makes a key pair per dev environment.
    tool_signing_key: str = ""

    # --- tool runner (P3-T7b2, ADR-0088): the sandbox launcher's Unix socket (ADR-0086), and the password of the
    # cluster login that makes each run's own database login (dcs_engine_runs, ADR-0087), which only the tool runner
    # and bootstrap hold.
    launcher_socket: str = "/run/dcs-launcher/launcher.sock"
    engine_runs_password: SecretStr | None = None

    # --- acquire worker (P4-T4b, ADR-0117): host names a connector may reach although they resolve to a private
    # address, for the vendor simulator in dev and CI. Staging and production refuse any (the egress guard, §8.8).
    acquire_private_hosts: list[str] = Field(default_factory=list)
    # The acquire worker's transit key pair (P4-Q7, ADR-0118), P-384 in base64 DER: control-api encrypts a source's
    # secret fields to the public half the moment they arrive; only the worker holds the private half and opens them.
    # Deployment-owned; scripts/gen_env.py makes a pair per dev environment. Empty: API sources cannot be connected.
    acquire_transit_public_key: str = ""
    acquire_transit_private_key: SecretStr = SecretStr("")
    # --- OAuth broker (P4-T5b, ADR-0122): the key that signs each sign-in's state (HMAC-SHA256, at least 32
    # characters; scripts/gen_env.py makes one per dev environment; empty: OAuth sources cannot be connected), and the
    # address vendors send the owner back to: the web app's /oauth/callback, which hands the code to control-api with
    # the owner's own session. Empty: ``web_base_url`` + ``/oauth/callback``. Deployment-owned, each registered with
    # every vendor's app.
    oauth_state_secret: SecretStr = SecretStr("")
    oauth_callback_url: str = ""
    # --- the vendor simulator (P4-T5b2, ADR-0122 §8): dev, CI and the demo only. Set, every OAuth provider signs in
    # and exchanges codes at the simulator, and every connector reads its cassettes from it: ``vendor_simulator_url``
    # where the services reach it, ``vendor_simulator_public_url`` where a browser does (empty: the same). Staging and
    # production refuse both; its host must also be in ``acquire_private_hosts`` for the worker to reach it.
    vendor_simulator_url: str = ""
    vendor_simulator_public_url: str = ""
    # --- webhooks (P4-T6c, ADR-0127): control-api's address as vendors reach it, the start of every source's hook
    # URL (``/v1/hooks/...``). Deployment-owned; https in staging and prod.
    webhook_base_url: str = "http://localhost:8001"
    # --- the Bridge (P5-T3b, ADR-0158): the key pairing codes are kept under (HMAC-SHA256, at least 32 characters).
    # Only control-api, which makes codes, and the relay, which looks them up, hold it: the codes in the Control DB say
    # nothing to anyone else. Empty: no machine can be paired.
    bridge_pairing_key: SecretStr = SecretStr("")
    # The public keys the Bridge Agent's releases are signed with (P5-T4c, ADR-0169): the one in use and the next, as
    # "id=key,id=key", a key being base64 of its DER (P-256); the agents of this deployment are built with the same.
    # Staff may roll out only what one of them signed. Empty: no release is taken.
    bridge_update_keys: str = ""

    # --- orchestration & messaging
    temporal_host: str = "localhost:7233"
    temporal_namespace: str = "default"
    temporal_task_queue: str = "control"
    redis_url: str = "redis://localhost:6379/0"

    # --- email
    smtp_host: str = "localhost"
    smtp_port: int = 1025
    smtp_user: str | None = None
    smtp_password: SecretStr | None = None
    smtp_tls: bool = False
    mail_from: str = "DCS-PIS <no-reply@dcs-pis.local>"
    web_base_url: str = "http://localhost:3000"

    # --- limits & policies
    max_orgs_per_user: int = 3
    invite_ttl_days: int = 7
    deprovision_default_pending_days: int = 30
    # Add-ons free until P8 brings billing (P3-T6a, ADR-0093): unset, on in local and CI and off in staging and prod
    addons_free: bool | None = None
    cors_origins: list[str] = Field(
        default_factory=lambda: ["http://localhost:3000", "http://localhost:3001"]
    )

    @model_validator(mode="after")
    def _addons_free_follows_the_environment(self) -> ControlSettings:
        if self.addons_free is None:  # derived, not set: the panel shows it as the default
            object.__setattr__(self, "addons_free", not self.is_production_like)
        return self

    @model_validator(mode="after")
    def _immutable_raw_zones_in_production(self) -> ControlSettings:
        if self.is_production_like and self.object_lock_mode != "compliance":
            raise ValueError("object_lock_mode must be 'compliance' in staging and prod (ADR-0016)")
        return self

    @model_validator(mode="after")
    def _transit_keys_are_p384(self) -> ControlSettings:
        from dcs_vault.transit import load_private, load_public

        if self.acquire_transit_public_key:
            load_public(
                self.acquire_transit_public_key
            )  # TransitKeyError is a ValueError: settings refuse it
        if self.acquire_transit_private_key.get_secret_value():
            load_private(self.acquire_transit_private_key.get_secret_value())
        return self

    @model_validator(mode="after")
    def _no_private_vendor_hosts_in_production(self) -> ControlSettings:
        if self.is_production_like and self.acquire_private_hosts:
            raise ValueError("acquire_private_hosts must be empty in staging and prod (ADR-0117)")
        return self

    @model_validator(mode="after")
    def _no_vendor_simulator_in_production(self) -> ControlSettings:
        if self.is_production_like and (self.vendor_simulator_url or self.vendor_simulator_public_url):
            raise ValueError("vendor_simulator_url must be empty in staging and prod (ADR-0122)")
        return self

    @model_validator(mode="after")
    def _oauth_state_secret_is_long_enough(self) -> ControlSettings:
        secret = self.oauth_state_secret.get_secret_value()
        if secret and len(secret) < 32:
            raise ValueError("oauth_state_secret must be at least 32 characters (ADR-0122)")
        return self

    @model_validator(mode="after")
    def _bridge_pairing_key_is_long_enough(self) -> ControlSettings:
        key = self.bridge_pairing_key.get_secret_value()
        if key and len(key) < 32:
            raise ValueError("bridge_pairing_key must be at least 32 characters (ADR-0158)")
        return self

    @model_validator(mode="after")
    def _bridge_update_keys_are_p256(self) -> ControlSettings:
        from control_api.release_keys import parse_keys

        parse_keys(self.bridge_update_keys)  # a ValueError: settings refuse it
        return self

    @model_validator(mode="after")
    def _webhooks_over_https_in_production(self) -> ControlSettings:
        if self.is_production_like and not self.webhook_base_url.startswith("https://"):
            raise ValueError("webhook_base_url must be https in staging and prod (ADR-0127)")
        return self

    @property
    def oauth_redirect_uri(self) -> str:
        """Where a vendor sends the owner back after signing in (ADR-0122)."""
        return self.oauth_callback_url or f"{self.web_base_url.rstrip('/')}/oauth/callback"

    def issuers(self) -> list[IssuerConfig]:
        def jwks(issuer: str, override: str | None) -> str:
            return override or f"{issuer.rstrip('/')}/protocol/openid-connect/certs"

        return [
            IssuerConfig(
                "customer", self.oidc_issuer, self.oidc_audience, jwks(self.oidc_issuer, self.oidc_jwks_url)
            ),
            IssuerConfig(
                "staff",
                self.staff_oidc_issuer,
                self.staff_oidc_audience,
                jwks(self.staff_oidc_issuer, self.staff_oidc_jwks_url),
            ),
        ]


@lru_cache(maxsize=1)
def get_settings() -> ControlSettings:
    return ControlSettings()

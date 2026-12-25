"""Tenant isolation test generator (SPEC §14.6) — blocking in CI.

1. Introspect the OpenAPI specs of control-api and data-api.
2. Every route must be classified in ROUTES; an unclassified (new) route fails the build.
3. For every tenant-scoped route: create tenants A and B, seed objects in B, then call the route as A using B's
   IDs in the path and B's org in the header. Expect 403/404 — never data. Afterwards B's objects are unchanged.

Routes are read from the app itself, not only from OpenAPI, so hidden routes (health, ``/internal``) are classified
too. ``internal`` routes are machine-to-machine (e.g. tusd hooks) and must refuse callers without their key.
"""

from __future__ import annotations

import re
import uuid
from typing import Any

import pytest

from dcs_cbm import CBM_VERSION
from dcs_contracts.workflows import (
    INSIGHT_PIN_WORKFLOW,
    MAPPING_DECISION_WORKFLOW,
    MAPPING_EDIT_WORKFLOW,
    MAPPING_HELP_WORKFLOW,
    MAPPING_TRIAL_WORKFLOW,
    PROPOSAL_DECISION_WORKFLOW,
)

pytestmark = [pytest.mark.integration, pytest.mark.isolation]

# Isolation class per route: tenant | user | public | staff | internal | health
CONTROL_ROUTES: dict[str, str] = {
    "GET /healthz": "health",
    "GET /readyz": "health",
    "GET /v1/me": "user",
    "POST /v1/orgs": "user",
    "GET /v1/orgs/{org_id}": "tenant",
    "PATCH /v1/orgs/{org_id}/profile": "tenant",
    "GET /v1/orgs/{org_id}/members": "tenant",
    "POST /v1/orgs/{org_id}/invites": "tenant",
    "DELETE /v1/orgs/{org_id}/invites/{invite_id}": "tenant",
    "PATCH /v1/memberships/{membership_id}": "tenant",
    "DELETE /v1/memberships/{membership_id}": "tenant",
    "GET /v1/invites/{token}": "public",
    "POST /v1/invites/{token}/accept": "user",
    "GET /v1/audit": "tenant",
    "GET /v1/notifications": "tenant",
    "POST /v1/notifications/{notification_id}/read": "tenant",
    "POST /v1/notifications/read-all": "tenant",
    "GET /v1/notification-preferences": "tenant",
    "PUT /v1/notification-preferences": "tenant",
    "GET /v1/flags": "tenant",
    "GET /v1/security/summary": "tenant",
    "GET /v1/admin/me": "staff",
    "GET /v1/admin/dashboard": "staff",
    "GET /v1/admin/tenants": "staff",
    "GET /v1/admin/tenants/{org_id}": "staff",
    "POST /v1/admin/tenants/{org_id}/deprovision": "staff",
    "POST /v1/admin/tenants/{org_id}/retry-provisioning": "staff",
    "GET /v1/admin/audit": "staff",
    "GET /v1/admin/audit/verification": "staff",
    "POST /v1/admin/audit/verify": "staff",
    "GET /v1/admin/flags": "staff",
    "PUT /v1/admin/flags": "staff",
    "DELETE /v1/admin/flags/{key}": "staff",
    # control panel (Phase 0.5)
    "GET /v1/admin/config": "staff",
    "PUT /v1/admin/config/{key}": "staff",
    "DELETE /v1/admin/config/{key}": "staff",
    "GET /v1/admin/config/{key}/history": "staff",
    "POST /v1/admin/config/{key}/revert/{version}": "staff",
    "PUT /v1/admin/secrets/{key}": "staff",
    "DELETE /v1/admin/secrets/{key}": "staff",
    "GET /v1/admin/regions": "staff",
    "POST /v1/admin/regions": "staff",
    "PATCH /v1/admin/regions/{code}": "staff",
    "GET /v1/admin/countries": "staff",
    "PATCH /v1/admin/countries/{code}": "staff",
    # Phase 2 consoles: M-11 (ADR-0076), M-07 (ADR-0077)
    "GET /v1/admin/llm": "staff",
    "GET /v1/admin/model": "staff",
    "GET /v1/admin/model/entities/{name}": "staff",
    # M-08 concierge queue (ADR-0078)
    "GET /v1/admin/concierge": "staff",
    "GET /v1/admin/concierge/{case_id}": "staff",
    "PATCH /v1/admin/concierge/{case_id}": "staff",
    # M-09 tool registry (ADR-0085)
    "POST /v1/admin/registry/tools": "staff",
    "GET /v1/admin/registry/tools": "staff",
    "GET /v1/admin/registry/tools/{tool_id}": "staff",
    "GET /v1/admin/registry/tools/{tool_id}/versions/{version}": "staff",
    "POST /v1/admin/registry/tools/{tool_id}/versions/{version}/retire": "staff",  # ADR-0110
    "POST /v1/admin/registry/tools/{tool_id}/retire": "staff",
    "POST /v1/admin/registry/tools/{tool_id}/versions/{version}/publish": "staff",  # ADR-0112
    "POST /v1/admin/registry/tools/{tool_id}/versions/{version}/contract-test": "staff",
    # M-06 the Bridge Agent's releases (ADR-0169)
    "GET /v1/admin/bridge/releases": "staff",
    "POST /v1/admin/bridge/releases": "staff",
    "PATCH /v1/admin/bridge/releases/{version}": "staff",
    # and every organisation's paired computers (ADR-0170)
    "GET /v1/admin/bridge/agents": "staff",
    "POST /v1/admin/bridge/agents/{agent_id}/revoke": "staff",
    "GET /v1/public/brand": "public",
    "GET /v1/public/countries": "public",
    # received files (Phase 1)
    "POST /v1/uploads": "tenant",
    "GET /v1/uploads": "tenant",
    "GET /v1/uploads/{upload_id}": "tenant",
    "POST /v1/uploads/{upload_id}/reingest": "tenant",
    "POST /internal/tus/hooks": "internal",
    # e-mail-in (P1-T9a): the org's one address (no IDs in the path) and the mail adapter's endpoint
    "GET /v1/inbound-address": "tenant",
    "POST /v1/inbound-address": "tenant",
    "PATCH /v1/inbound-address": "tenant",
    "PUT /v1/inbound-address/allowed-senders": "tenant",
    "POST /v1/inbound-address/rotate": "tenant",
    "POST /internal/mail/accept": "internal",
    "POST /internal/mail/received": "internal",
    "GET /v1/sftp": "tenant",
    "POST /v1/sftp/keys": "tenant",
    "DELETE /v1/sftp/keys/{key_id}": "tenant",
    "POST /internal/sftp/login": "internal",
    "POST /internal/sftp/open": "internal",
    "POST /internal/sftp/received": "internal",
    "POST /internal/sftp/cancel": "internal",
    # onboarding (P1-T12b1, ADR-0038)
    "GET /v1/business-profile/options": "tenant",
    "GET /v1/consent": "tenant",
    "PUT /v1/consent": "tenant",
    # sources and runs (P1-T12b2, ADR-0039)
    "GET /v1/sources": "tenant",
    "POST /v1/sources": "tenant",
    "GET /v1/sources/{source_id}": "tenant",
    "PATCH /v1/sources/{source_id}": "tenant",
    "GET /v1/sources/{source_id}/runs": "tenant",
    "GET /v1/sources/{source_id}/runs/{run_id}": "tenant",
    "POST /v1/sources/{source_id}/runs/{run_id}/retry": "tenant",
    "POST /v1/sources/{source_id}/check": "tenant",
    "POST /v1/sources/{source_id}/discover": "tenant",
    "POST /v1/sources/{source_id}/sync": "tenant",
    # what a database source holds (P5-T2a2, ADR-0154); with a real discovery: services/control_api/tests/
    # test_database_sources.py::test_another_organisation_sees_nothing_of_a_database
    "POST /v1/sources/{source_id}/certificate": "tenant",
    "POST /v1/sources/{source_id}/key-pair": "tenant",
    "POST /v1/sources/{source_id}/ssh-host-key": "tenant",
    "GET /v1/sources/{source_id}/tables": "tenant",
    "GET /v1/sources/{source_id}/tables/{stream}": "tenant",
    # webhooks (P4-T6c, ADR-0127): a source's signing secret, and the vendors' intake, which reads only the
    # organisation its path names and keeps nothing for a source that is not that organisation's
    "POST /v1/sources/{source_id}/webhook-secret": "tenant",
    "POST /v1/hooks/{connector}/{org_id}/{source_id}": "public",
    "GET /v1/connectors": "tenant",
    "GET /v1/connectors/{connector_id}": "tenant",
    "GET /v1/catalog": "tenant",
    "GET /v1/catalog/{catalog_id}": "tenant",
    # M-04, the connector registry (ADR-0132): staff read and change platform-scope catalog rows only
    "GET /v1/admin/connectors": "staff",
    "GET /v1/admin/connectors/{catalog_id}": "staff",
    "PATCH /v1/admin/connectors/{catalog_id}": "staff",
    "GET /v1/admin/catalog/candidates": "staff",
    "POST /v1/admin/catalog/candidates/triage": "staff",
    "POST /v1/acquisition-plan": "tenant",
    "POST /v1/catalog/requests": "tenant",  # S-02's "Request a connector": a candidate of the caller's org (ADR-0144)
    "GET /v1/acquisition-plan": "tenant",
    "PATCH /v1/acquisition-plan/{item_id}": "tenant",  # O-03's checklist: the caller's own items (ADR-0145)
    "PUT /v1/sources/{source_id}/files": "tenant",  # a drive source's picks (ADR-0147)
    "GET /v1/sources/{source_id}/picker": "tenant",  # how a drive's files are picked (ADR-0148)
    "GET /v1/sources/{source_id}/drive": "tenant",  # a drive folder listed for DCS's picker (ADR-0148)
    # the Bridge (P5-T3b, ADR-0158): the caller's organisation's agents and codes; revoking B's agent from A is 404
    "POST /v1/bridge/pairing-codes": "tenant",
    "GET /v1/bridge/agents": "tenant",
    "GET /v1/bridge/installers": "tenant",  # the same files for everyone: a release has no owner's data (ADR-0181)
    "DELETE /v1/bridge/agents/{agent_id}": "tenant",
    "POST /v1/bridge/agents/{agent_id}/companies": "tenant",
    "GET /v1/oauth/{provider}/start": "tenant",
    "GET /v1/oauth/callback": "tenant",
    "POST /v1/mappings/{spec_id}/decision": "tenant",
    "PUT /v1/mappings/{dataset_id}": "tenant",
    "POST /v1/mappings/{dataset_id}/dry-run": "tenant",
    "POST /v1/tps/replay": "tenant",
    # asking the DCS team about a dataset's mapping (P2-T13d3, ADR-0078)
    "POST /v1/mappings/{dataset_id}/help": "tenant",
    "GET /v1/mappings/{dataset_id}/help": "tenant",
    # running a tool (P3-T8a1, ADR-0089): the tool is the registry's, the run the caller's organisation's
    "POST /v1/tools/{tool_id}/runs": "tenant",
    # the toolkit recommendation (P3-T5b1, ADR-0092): asked for and read for the caller's organisation only
    "POST /v1/assessments": "tenant",
    "GET /v1/toolkit/recommendation": "tenant",
    # activating a tool (P3-T6a, ADR-0093): the caller's organisation's toolkit only
    "POST /v1/toolkit/activate": "tenant",
    "GET /v1/toolkit/activations": "tenant",
    # pausing and resuming a tool (P3-T9c1, ADR-0098): the caller's organisation's toolkit only
    "PATCH /v1/toolkit/activations/{tool_id}": "tenant",
    # the marketplace (P3-T9b1, ADR-0096): platform data, read only as a member of the caller's organisation
    "GET /v1/registry/tools": "tenant",
    "GET /v1/registry/tools/{tool_id}": "tenant",
    # deciding about an action proposal (P3-T8c1, ADR-0106): in the caller's organisation's tenant only
    "POST /v1/proposals/{proposal_id}/decisions": "tenant",
    # pinning an insight for the organisation (P3-T8c2, ADR-0107): in the caller's organisation's tenant only
    "PUT /v1/insights/{insight_id}/pin": "tenant",
    "DELETE /v1/insights/{insight_id}/pin": "tenant",
}

DATA_ROUTES: dict[str, str] = {
    "GET /healthz": "health",
    "GET /readyz": "health",
    "GET /v1/tenant": "tenant",
    "GET /v1/datasets": "tenant",
    "GET /v1/datasets/{dataset_id}": "tenant",
    "GET /v1/datasets/{dataset_id}/rows": "tenant",
    "GET /v1/datasets/{dataset_id}/profile": "tenant",
    "GET /v1/documents": "tenant",
    "GET /v1/documents/search": "tenant",
    "GET /v1/documents/{document_id}": "tenant",
    "GET /v1/documents/{document_id}/chunks": "tenant",
    "GET /v1/core": "tenant",
    "GET /v1/core/{entity}": "tenant",
    "GET /v1/core/{entity}/{record_id}": "tenant",
    "GET /v1/reviews": "tenant",
    "GET /v1/reviews/{review_id}": "tenant",
    "GET /v1/drp": "tenant",
    "GET /v1/mappings": "tenant",
    "GET /v1/mappings/{dataset_id}": "tenant",
    "GET /v1/mappings/{dataset_id}/previews/{preview_id}": "tenant",
    "GET /v1/tps": "tenant",
    "GET /v1/tps/{version}": "tenant",
    "POST /v1/dsl/validate": "tenant",
    # tool runs and their results (P3-T8a1, ADR-0089)
    "GET /v1/tools/{tool_id}/runs": "tenant",
    "GET /v1/results/runs/{tool_run_id}": "tenant",
    # a run's log lines and files (P3-T7c1, ADR-0102)
    "GET /v1/results/runs/{tool_run_id}/logs": "tenant",
    "GET /v1/results/runs/{tool_run_id}/artifacts/{artifact_key}": "tenant",
    # T-06's feed, its share link and open proposals (P3-T8c2, ADR-0107)
    "GET /v1/insights": "tenant",
    "GET /v1/insights/tools": "tenant",
    "GET /v1/insights/{insight_id}": "tenant",
    "GET /v1/proposals": "tenant",
}
# Path parameters that select what to list, not whose object to read: a route with only these answers for A.
SELECTORS = {"entity", "tool_id", "connector_id", "provider", "catalog_id"}

# A body, or a callable building one from the victim's IDs (so attacks can reference B's objects).
BODIES: dict[str, Any] = {
    "POST /v1/mappings/{spec_id}/decision": {"decision": "reject"},
    "POST /v1/proposals/{proposal_id}/decisions": {"decision": "reject"},
    "POST /v1/mappings/{dataset_id}/help": {"reason": "other"},
    "POST /v1/acquisition-plan": {"tools": [{"name": "Shop till"}]},
    "POST /v1/catalog/requests": {"name": "Shop till"},
    "PATCH /v1/acquisition-plan/{item_id}": {"status": "skipped"},
    "PUT /v1/sources/{source_id}/files": {"files": [{"id": "a1", "name": "a.csv"}]},
    "POST /v1/bridge/agents/{agent_id}/companies": {"resource_id": str(uuid.uuid4())},
    "POST /v1/tools/{tool_id}/runs": {"params": {}},
    "POST /v1/toolkit/activate": {"tool_id": "ref.revenue_by_month"},
    "PATCH /v1/toolkit/activations/{tool_id}": {"status": "paused"},
    "PATCH /v1/admin/concierge/{case_id}": {"status": "closed"},
    "POST /v1/admin/registry/tools": {"repository": "tools/ref.echo", "digest": "sha256:" + "0" * 64},
    "PUT /v1/mappings/{dataset_id}": {
        "base_version": 1,
        "spec": {"target_entity": "person", "source_pk": 'col("secret")', "fields": {}},
    },
    "POST /v1/mappings/{dataset_id}/dry-run": {
        "spec": {"target_entity": "person", "source_pk": 'col("secret")', "fields": {}},
    },
    # B's TPS version and batch: the replay is started for A's tenant, whose worker finds neither.
    "POST /v1/tps/replay": lambda ids: {"tps_version": ids["version"], "from_batch": ids["batch_id"]},
    # data-api: the expression is checked against B's dataset, with B's dataset as a lookup too.
    "POST /v1/dsl/validate": lambda ids: {
        "dataset_id": ids["dataset_id"],
        "expr": 'lookup(theirs, "secret", col("secret"), "secret")',
        "lookups": {"theirs": ids["dataset_id"]},
        "at": 4,
    },
    "PATCH /v1/orgs/{org_id}/profile": {"name": "pwned"},
    "POST /v1/orgs/{org_id}/invites": {"email": "intruder@example.test", "role": "viewer"},
    "PATCH /v1/memberships/{membership_id}": {"role": "viewer"},
    "PUT /v1/notification-preferences": {
        "items": [{"event_type": "member.joined", "email": False, "in_app": False}]
    },
    "POST /v1/admin/tenants/{org_id}/deprovision": {"confirm_slug": "x", "reason": "attack"},
    "PUT /v1/admin/flags": {"key": "system.maintenance", "scope": "global", "value": True},
    "PUT /v1/admin/config/{key}": {"value": "pwned"},
    "PUT /v1/admin/secrets/{key}": {"value": "pwned"},
    "POST /v1/admin/regions": {"code": "xx-evil-1", "name": "Evil"},
    "PATCH /v1/admin/regions/{code}": {"status": "disabled"},
    "PATCH /v1/admin/countries/{code}": {"signup_enabled": True},
    "POST /v1/uploads": lambda ids: {"filename": "steal.csv", "size": 10, "source_id": ids["source_id"]},
    "PATCH /v1/inbound-address": {"status": "disabled"},
    "PUT /v1/inbound-address/allowed-senders": {"senders": ["intruder@evil.example"]},
    "POST /internal/mail/accept": lambda ids: {
        "message_id": "attack-1",
        "size": 10,
        "from": ["intruder@evil.example"],
        "recipients": [ids["inbound_address"]],
    },
    "POST /internal/mail/received": lambda ids: {
        "message_id": "attack-1",
        "uploads": [{"upload_id": ids["upload_id"], "size": 10}],
    },
    "POST /v1/sftp/keys": lambda ids: {"name": "intruder", "public_key": ids["sftp_public_key"]},
    "PUT /v1/consent": {"dpa_version": "2026-12-01", "accept_dpa": True, "llm_mode": "off"},
    "PATCH /v1/sources/{source_id}": {"name": "pwned", "status": "paused"},
    "POST /v1/sources/{source_id}/sync": {"full_refresh": []},
    "POST /v1/sources": {  # a connector no test records: A's own request ends at the checks (422)
        "channel": "api",
        "connector": "isolation_none",
        "name": "pwned",
        "auth_type": "api_key",
        "settings": {"start_date": "2026-01-01"},
        "credentials": {"api_key": "pwned"},
    },
    "POST /internal/sftp/login": lambda ids: {
        "username": ids["slug"],
        "fingerprint": ids["sftp_fingerprint"],
    },
    "POST /internal/sftp/open": lambda ids: {"key_id": ids["key_id"], "filename": "steal.csv"},
    "POST /internal/sftp/received": lambda ids: {
        "key_id": ids["key_id"],
        "upload_id": ids["upload_id"],
        "size": 10,
    },
    "POST /internal/sftp/cancel": lambda ids: {
        "key_id": ids["key_id"],
        "upload_id": ids["upload_id"],
        "reason": "cancelled",
    },
    "POST /internal/tus/hooks": lambda ids: {
        "Type": "post-terminate",
        "Event": {"Upload": {"ID": ids["tus_id"], "Size": 10, "Offset": 0, "MetaData": {}}},
    },
}


# Query strings built from the victim's IDs: a route with one reads B's object (403 or 404, or 400 for a state that is
# not the caller's, ADR-0122), so it never answers with data.
QUERIES: dict[str, Any] = {
    "GET /v1/oauth/{provider}/start": lambda ids: {"source_id": ids["source_id"]},
    "GET /v1/oauth/callback": lambda ids: {"state": ids["oauth_state"], "code": "stolen-code"},
}


def b_state(t: dict[str, Any]) -> str:
    """A sign-in state as this deployment signs it for B's source and person: the signature holds, the owner differs."""
    from datetime import UTC, datetime, timedelta

    from control_api.oauth import StateClaims, sign_state
    from control_api.testing import OAUTH_STATE_SECRET

    b = t["b"]
    claims = StateClaims(
        uuid.uuid4(),
        uuid.UUID(b["org"]["id"]),
        uuid.UUID(b["membership"]["user_id"]),
        uuid.UUID(b["upload"]["source_id"]),
        "hubspot",
        int((datetime.now(UTC) + timedelta(minutes=5)).timestamp()),
    )
    return sign_state(OAUTH_STATE_SECRET.encode(), claims)


def ssh_public_key() -> str:
    """A fresh OpenSSH Ed25519 public key line."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ed25519

    public = ed25519.Ed25519PrivateKey.generate().public_key()
    return public.public_bytes(serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH).decode()


def routes_from_app(app: Any) -> set[str]:
    """Every API route, including those hidden from OpenAPI (docs pages are not API routes).

    FastAPI >= 0.16x keeps included routers nested; ``iter_route_contexts`` flattens them with their prefixes.
    """
    from fastapi.routing import APIRoute, iter_route_contexts

    return {
        f"{method} {ctx.path}"
        for ctx in iter_route_contexts(app.routes)
        if isinstance(ctx.original_route, APIRoute)
        for method in ctx.methods or ()
        if method in ("GET", "POST", "PUT", "PATCH", "DELETE")
    }


def fill(path: str, ids: dict[str, str]) -> str:
    return re.sub(r"\{(\w+)\}", lambda m: ids.get(m.group(1), str(uuid.uuid4())), path)


async def call(client: Any, route: str, ids: dict[str, str], headers: dict[str, str]) -> Any:
    method, path = route.split(" ", 1)
    body, query = BODIES.get(route), QUERIES.get(route)
    return await client.request(
        method,
        fill(path, ids),
        params=query(ids) if query else None,
        json=body(ids) if callable(body) else body,
        headers=headers,
    )


def decisions_in(registry: Any) -> Any:
    """The decision workflow as the mapping worker runs it: ``store.record`` in the database of the organisation
    the API named (from the caller's membership)."""
    from dcs_common.tenant import TenantContext
    from dcs_contracts.workflows import DecisionInput, DecisionResult
    from mapping_worker import store

    async def decide(inp: DecisionInput) -> DecisionResult:
        ctx = TenantContext(uuid.UUID(inp.org_id), inp.tenant_id)
        async with registry.tenant_db(ctx) as conn:
            done = await store.record(conn, uuid.UUID(inp.spec_id), inp.decision, uuid.UUID(inp.user_id))
        return DecisionResult(inp.spec_id, done.outcome, done.status, done.dataset_id, done.version)

    return decide


def proposals_in(registry: Any) -> Any:
    """The proposal decision workflow as the tool runner runs it: ``proposals.decide`` in the database of the
    organisation the API named (from the caller's membership)."""
    from datetime import UTC, datetime

    from dcs_common.tenant import TenantContext
    from dcs_contracts.workflows import ProposalDecisionInput, ProposalDecisionResult
    from tool_runner import proposals

    async def decide(inp: ProposalDecisionInput) -> ProposalDecisionResult:
        ctx = TenantContext(uuid.UUID(inp.org_id), inp.tenant_id)
        async with registry.tenant_db(ctx) as conn:
            return await proposals.decide(conn, inp, datetime.now(UTC))

    return decide


def pins_in(registry: Any) -> Any:
    """The pin workflow as the tool runner runs it: ``pins.pin`` in the database of the organisation the API named
    (from the caller's membership)."""
    from datetime import UTC, datetime

    from dcs_common.tenant import TenantContext
    from dcs_contracts.workflows import InsightPinInput, InsightPinResult
    from tool_runner import pins

    async def pin(inp: InsightPinInput) -> InsightPinResult:
        ctx = TenantContext(uuid.UUID(inp.org_id), inp.tenant_id)
        async with registry.tenant_db(ctx) as conn:
            return await pins.pin(conn, inp, datetime.now(UTC))

    return pin


def edits_in(registry: Any) -> Any:
    """The edit workflow's first steps as the mapping worker takes them, in the database of the organisation the API
    named: a dataset that is not there is ``not_found``; one that is answers ``conflict`` (no base version matches),
    so nothing is written."""
    from dcs_common.tenant import TenantContext
    from dcs_contracts.workflows import EditInput, EditResult
    from mapping_worker import store

    async def edit(inp: EditInput) -> EditResult:
        ctx = TenantContext(uuid.UUID(inp.org_id), inp.tenant_id)
        async with registry.tenant_db(ctx) as conn:
            if not await store.committed(conn, uuid.UUID(inp.dataset_id)):
                return EditResult(store.NOT_FOUND)
            latest = await store.latest(conn, uuid.UUID(inp.dataset_id))
        return EditResult(store.CONFLICT, version=(latest.version if latest else 0) + 100)

    return edit


async def put_preview(
    registry: Any, org: dict[str, Any], dataset_id: str, user_id: str, before: dict[str, str]
) -> str:
    """A live dry run's preview as the transform worker writes it (ADR-0073), in ``org``'s database."""
    import json

    from dcs_common.tenant import TenantContext

    preview = uuid.uuid4()
    async with registry.tenant_db(TenantContext(uuid.UUID(org["id"]), org["tenant_id"])) as conn:
        await conn.execute(
            "INSERT INTO mapping.dry_run_preview (id, dataset_id, requested_by, summary, rows) "
            "VALUES ($1, $2, $3, '{\"passed\": true}', $4::jsonb)",
            preview,
            uuid.UUID(dataset_id),
            f"user:{user_id}",
            json.dumps([{"row_no": 1, "before": before, "after": {}, "reasons": []}]),
        )
    return str(preview)


def trials_in(registry: Any) -> Any:
    """The live dry run as the transform worker answers it, in the database of the organisation the API named: a
    dataset that is not there is ``not_found``; one that is gets a preview for the person who asked."""
    from dcs_common.tenant import TenantContext
    from dcs_contracts.workflows import TrialInput, TrialResult
    from mapping_worker import store

    async def trial(inp: TrialInput) -> TrialResult:
        ctx = TenantContext(uuid.UUID(inp.org_id), inp.tenant_id)
        async with registry.tenant_db(ctx) as conn:
            if not await store.committed(conn, uuid.UUID(inp.dataset_id)):
                return TrialResult("not_found")
        org = {"id": inp.org_id, "tenant_id": inp.tenant_id}
        preview = await put_preview(registry, org, inp.dataset_id, inp.user_id, {"x": "own"})
        return TrialResult("ran", preview, True, 1)

    return trial


def helps_in(registry: Any) -> Any:
    """The help workflow as the mapping worker answers it, in the database of the organisation the API named: a
    dataset that is not there is ``not_found``."""
    from dcs_common.tenant import TenantContext
    from dcs_contracts.workflows import HelpInput, HelpSubject
    from mapping_worker import store

    async def ask(inp: HelpInput) -> HelpSubject:
        ctx = TenantContext(uuid.UUID(inp.org_id), inp.tenant_id)
        async with registry.tenant_db(ctx) as conn:
            found = await store.subject(conn, uuid.UUID(inp.dataset_id))
        if found is None:
            return HelpSubject("not_found")
        return HelpSubject("found", rows=found.rows, columns=found.columns, reasons=list(found.reasons))

    return ask


B_TPS = "7.3.9"
# B's cell value as itself: a UUID's hex can hold the same three characters (``...9c3b-14f7...``)
B_VALUE = re.compile(r"(?<![0-9a-fA-F-])b-1(?![0-9a-fA-F])")


async def put_tps(registry: Any, org: dict[str, Any], version: str, dataset: Any) -> str:
    """A current TPS version naming ``dataset``, as the mapping worker records one (ADR-0068); returns its hash."""
    from dcs_cbm import CBM_VERSION
    from dcs_cbm.tps import TpsDataset, document
    from dcs_common.tenant import TenantContext

    item = TpsDataset(
        dataset_id=uuid.UUID(dataset.dataset_id),
        batch_id=uuid.UUID(dataset.batch_id),
        source_id=dataset.source_id,
        stream=dataset.stream,
        target_entity="person",
        mapping_spec_id=uuid.uuid4(),
        mapping_spec_version=1,
        spec_hash="sha256:" + uuid.uuid4().hex * 2,
    )
    doc = document(version, CBM_VERSION, [item])
    async with registry.tenant_db(TenantContext(uuid.UUID(org["id"]), org["tenant_id"])) as conn:
        await conn.execute(
            "INSERT INTO mapping.tps_version (version, hash, cbm_version, tps, reason, created_by, is_current) "
            "VALUES ($1, $2, $3, $4::jsonb, 'seeded', 'system', true)",
            version,
            doc.hash,
            CBM_VERSION,
            doc.model_dump_json(),
        )
    return doc.hash


def registry_for(control: Any, s3_client: Any) -> Any:
    from control_api.registry import RegistryActivities

    return RegistryActivities(control.settings, s3_client, control.state.workflows.activities.role_password)


@pytest.fixture(scope="module")
async def tenants(control: Any, cluster: Any, s3_client: Any) -> dict[str, Any]:
    """Tenant A (attacker) and tenant B (victim) with objects seeded in B."""
    from control_api.testing import (
        insight_of,
        seed_agent,
        seed_core,
        seed_dataset,
        seed_document,
        seed_drp,
        seed_proposal,
        seed_review,
        seed_spec,
        seed_tool_run,
    )

    owner_a, org_a = await control.signup("Tenant A Attacker", "IN")
    owner_b, org_b = await control.signup("Tenant B Victim", "IN")
    hb = control.auth(owner_b, org_b["id"])
    member_b, member_email = await control.user()
    inv = await control.client.post(
        f"/v1/orgs/{org_b['id']}/invites", json={"email": member_email, "role": "viewer"}, headers=hb
    )
    token = re.search(r"/auth/invite/([\w-]+)", control.state.mailer.sent[-1].text).group(1)  # type: ignore[union-attr]
    await control.client.post(f"/v1/invites/{token}/accept", headers=control.auth(member_b))
    pending = await control.client.post(
        f"/v1/orgs/{org_b['id']}/invites",
        json={"email": "pending@example.test", "role": "analyst"},
        headers=hb,
    )
    team = (await control.client.get(f"/v1/orgs/{org_b['id']}/members", headers=hb)).json()
    membership_b = next(m for m in team["members"] if m["role"] == "viewer")
    notes = (await control.client.get("/v1/notifications", headers=hb)).json()
    upload = await control.client.post("/v1/uploads", json={"filename": "b.csv", "size": 10}, headers=hb)
    assert inv.status_code == pending.status_code == upload.status_code == 201
    # B's transfer is under way, so a hook replayed with B's tus ID would change state if it got through.
    from control_api.testing import TUS_HOOK_SECRET

    started = await control.client.post(
        "/internal/tus/hooks",
        headers={"X-DCS-Hook-Key": TUS_HOOK_SECRET},
        json={
            "Type": "pre-create",
            "Event": {"Upload": {"Size": 10, "MetaData": {"ticket": upload.json()["ticket"]}}},
        },
    )
    tus_id = started.json()["ChangeFileInfo"]["ID"]
    # B's e-mail-in address, with an allowlist an attacker would like to change.
    await control.client.post("/v1/inbound-address", headers=hb)
    inbound = await control.client.put(
        "/v1/inbound-address/allowed-senders", json={"senders": ["@victim.example"]}, headers=hb
    )
    assert inbound.status_code == 200
    # B's SFTP key: A must not see, revoke or log in with it.
    sftp_key = await control.client.post(
        "/v1/sftp/keys", json={"name": "B server", "public_key": ssh_public_key()}, headers=hb
    )
    assert sftp_key.status_code == 201, sftp_key.text
    # B's consent (accepted at sign-up, LLM mode masked): A must not change it.
    consent_b = (await control.client.get("/v1/consent", headers=hb)).json()
    assert consent_b["accepted"] is True and consent_b["llm_mode"] == "masked"
    # B's failed run of a stored file: A must not see it, retry it, rename or pause its source.
    run_b = await failed_run(control, org_b["id"], upload.json()["upload"]["source_id"])
    sources_b = (await control.client.get("/v1/sources", headers=hb)).json()
    # A registered, profiled dataset in each tenant (B's is the target; A's is the positive control).
    registry = registry_for(control, s3_client)
    dataset_a = await seed_dataset(registry, s3_client, org_a, {"item": ["a-1", "a-2"]}, name="Mine")
    dataset_b = await seed_dataset(
        registry, s3_client, org_b, {"secret": ["b-1", "b-2", "b-3"]}, name="Secret"
    )
    # A person in each tenant's core: B's name holds the words the leak checks look for.
    person_a = await seed_core(registry, org_a, "person", {"full_name": "Mine Person"}, dataset=dataset_a)
    person_b = await seed_core(
        registry, org_b, "person", {"full_name": "Secret b-1 Person"}, dataset=dataset_b
    )
    # A review item in each tenant: B's names B's dataset and an entity in its payload.
    review_a = await seed_review(registry, org_a, dataset_a, payload={"target_entity": "item"})
    review_b = await seed_review(
        registry, org_b, dataset_b, payload={"target_entity": "person", "reasons": ["not_auto_acceptable"]}
    )
    # A Data Readiness Profile in each tenant (P2-T12): B's counts four locations, A's one.
    await seed_drp(registry, org_a, locations=1)
    await seed_drp(registry, org_b, locations=4)
    # A mapping version in each tenant, decided the way the mapping worker decides (P2-T8b1).
    spec_a = await seed_spec(registry, org_a, dataset_a)
    spec_b = await seed_spec(registry, org_b, dataset_b)
    control.state.workflows.handlers[MAPPING_DECISION_WORKFLOW] = decisions_in(registry)
    control.state.workflows.handlers[MAPPING_EDIT_WORKFLOW] = edits_in(registry)
    control.state.workflows.handlers[MAPPING_TRIAL_WORKFLOW] = trials_in(registry)
    control.state.workflows.handlers[MAPPING_HELP_WORKFLOW] = helps_in(registry)
    control.state.workflows.handlers[PROPOSAL_DECISION_WORKFLOW] = proposals_in(registry)
    control.state.workflows.handlers[INSIGHT_PIN_WORKFLOW] = pins_in(registry)
    # B asked the DCS team about its dataset (P2-T13d3): an open concierge case in B's organisation.
    help_b = await control.client.post(
        f"/v1/mappings/{dataset_b.dataset_id}/help", json={"reason": "fields"}, headers=hb
    )
    assert help_b.status_code == 200 and help_b.json()["created"] is True, help_b.text
    # A TPS version in each tenant (P2-T13b2c): B's has a version number A does not have, and a hash of its own.
    await put_tps(registry, org_a, "1.0.0", dataset_a)
    tps_b = await put_tps(registry, org_b, B_TPS, dataset_b)
    # A live dry run's preview in B, for B's owner (P2-T13b2b): its row holds B's value.
    me_b = (await control.client.get("/v1/me", headers=control.auth(owner_b))).json()["user"]["id"]
    preview_b = await put_preview(registry, org_b, dataset_b.dataset_id, me_b, {"secret": "b-1"})
    # A run of the same tool in each tenant (P3-T8a1): B's insight's title holds the word the leak checks look for.
    tool_run_a = await seed_tool_run(registry, org_a, title="Our revenue")
    tool_run_b = await seed_tool_run(registry, org_b, title="Secret revenue")
    # An open action proposal in each run (P3-T8c1): decided the way the tool runner decides.
    proposal_a = await seed_proposal(registry, org_a, tool_run_a)
    proposal_b = await seed_proposal(registry, org_b, tool_run_b)
    # Each run's insight (P3-T8c2): pinned the way the tool runner pins.
    insight_a = await insight_of(registry, org_a, tool_run_a)
    insight_b = await insight_of(registry, org_b, tool_run_b)
    # A paired Bridge Agent in each organisation (P5-T3b), written as the relay writes one.
    await seed_agent(cluster, org_a["id"])
    agent_b = await seed_agent(cluster, org_b["id"], hostname="B-SECRET-PC")
    # A document in each tenant: B's text holds the word A will search for.
    await seed_document(registry, s3_client, org_a, [(1, "text", None, "Our own minutes")])
    document_b = await seed_document(
        registry,
        s3_client,
        org_b,
        [(1, "title", None, "Secret plan"), (1, "text", None, "secret b-1 merger")],
    )
    return {
        "a": {
            "token": owner_a,
            "org": org_a,
            "dataset": dataset_a,
            "person": person_a,
            "review": review_a,
            "spec": spec_a,
            "proposal": proposal_a,
            "tool_run": tool_run_a,
            "insight": insight_a,
        },
        "b": {
            "dataset": dataset_b,
            "person": person_b,
            "review": review_b,
            "spec": spec_b,
            "preview": preview_b,
            "help": help_b.json(),
            "tps": tps_b,
            "document": document_b,
            "tool_run": tool_run_b,
            "proposal": proposal_b,
            "insight": insight_b,
            "token": owner_b,
            "org": org_b,
            "invite": pending.json(),
            "membership": membership_b,
            "notification": notes["items"][0],
            "upload": upload.json()["upload"],
            "tus_id": tus_id,
            "inbound": inbound.json(),
            "sftp_key": sftp_key.json(),
            "consent": consent_b,
            "run": run_b,
            "sources": sources_b,
            "agent": str(agent_b),
        },
    }


async def failed_run(control: Any, org_id: str, source_id: str) -> str:
    """A received file whose ingest failed on our side after it was stored: a run B could retry."""
    from datetime import UTC, datetime

    from control_api.models import SyncRun, Upload

    async with control.state.db.platform_tx() as s:
        upload = Upload(
            org_id=uuid.UUID(org_id),
            source_id=uuid.UUID(source_id),
            channel="upload",
            filename="b-failed.csv",
            ticket_hash=uuid.uuid4().bytes * 2,
            ticket_expires_at=datetime.now(UTC),
            status="failed",
            landing_key=f"tenants/b/landing/{uuid.uuid4()}",
            sha256="cd" * 32,
            size=10,
            error={"code": "INTERNAL_ERROR"},
        )
        s.add(upload)
        await s.flush()
        run = SyncRun(
            org_id=uuid.UUID(org_id),
            source_id=uuid.UUID(source_id),
            upload_id=upload.id,
            trigger="upload",
            status="failed",
            stats={"outcome": "failed", "reason": "INTERNAL_ERROR"},
            error={"code": "INTERNAL_ERROR"},
        )
        s.add(run)
        await s.flush()
        upload.sync_run_id = run.id
        return str(run.id)


def b_ids(t: dict[str, Any]) -> dict[str, str]:
    b = t["b"]
    return {
        "org_id": b["org"]["id"],
        "invite_id": b["invite"]["id"],
        "membership_id": b["membership"]["id"],
        "notification_id": b["notification"]["id"],
        "upload_id": b["upload"]["id"],
        "source_id": b["upload"]["source_id"],
        "run_id": b["run"],
        "stream": "orders",
        "tus_id": b["tus_id"],
        "inbound_address": b["inbound"]["address"],
        "key_id": b["sftp_key"]["id"],
        "sftp_fingerprint": b["sftp_key"]["fingerprint"],
        "sftp_public_key": ssh_public_key(),
        "slug": b["org"]["slug"],
        "dataset_id": b["dataset"].dataset_id,
        "document_id": b["document"].document_id,
        "batch_id": b["dataset"].batch_id,
        "entity": "person",
        "record_id": b["person"],
        "review_id": b["review"],
        "spec_id": b["spec"],
        "preview_id": b["preview"],
        "case_id": b["help"]["id"],
        "version": B_TPS,
        "token": "x" * 43,
        "key": "system.maintenance",
        "tool_id": "ref.revenue_by_month",
        "connector_id": "shop",
        "catalog_id": "razorpay",
        "provider": "hubspot",
        "oauth_state": b_state(t),
        "tool_run_id": b["tool_run"],
        "artifact_key": "main",
        "proposal_id": b["proposal"],
        "insight_id": b["insight"],
        "agent_id": b["agent"],
    }


async def test_every_control_route_is_classified(control: Any) -> None:
    actual = routes_from_app(control.app)
    assert actual - set(CONTROL_ROUTES) == set(), "new routes must declare their isolation behaviour"
    assert set(CONTROL_ROUTES) - actual == set(), "classified routes that no longer exist"


async def test_every_data_route_is_classified(data: Any) -> None:
    actual = routes_from_app(data.app)
    assert actual == set(DATA_ROUTES)


@pytest.mark.parametrize("route", sorted(r for r, c in CONTROL_ROUTES.items() if c == "internal"))
@pytest.mark.parametrize("auth", ["none", "customer", "staff"])
async def test_internal_routes_refuse_callers_without_the_key(
    control: Any, tenants: dict[str, Any], route: str, auth: str
) -> None:
    """Bearer tokens mean nothing on internal routes: without the shared key they do not exist (404)."""
    a = tenants["a"]
    headers = {
        "none": {},
        "customer": control.auth(a["token"], a["org"]["id"]),
        "staff": control.auth(control.tokens.staff("staff-x", ["staff_admin"])),
    }[auth]
    r = await call(control.client, route, b_ids(tenants), headers)
    assert r.status_code == 404, f"{route} → {r.status_code}"
    wrong = await call(control.client, route, b_ids(tenants), headers | {"X-DCS-Hook-Key": "guess"})
    assert wrong.status_code == 404


@pytest.mark.parametrize("route", sorted(r for r, c in CONTROL_ROUTES.items() if c == "tenant"))
async def test_tenant_route_with_b_ids_under_a_org(control: Any, tenants: dict[str, Any], route: str) -> None:
    """A's token, A's org header, B's object IDs → never B's data."""
    a = tenants["a"]
    r = await call(control.client, route, b_ids(tenants), control.auth(a["token"], a["org"]["id"]))
    if route in QUERIES:
        assert r.status_code in (400, 403, 404), f"{route} → {r.status_code} {r.text[:200]}"
        assert not any(v in r.text for v in b_ids(tenants).values() if len(v) == 36), f"{route} leaked"
    elif set(re.findall(r"\{(\w+)\}", route)) - SELECTORS:
        assert r.status_code in (403, 404), f"{route} → {r.status_code} {r.text[:200]}"
    else:
        # Routes without IDs (or with selectors only, such as a tool's ID) answer for A only: nothing from B may appear.
        assert r.status_code < 500
        for value in b_ids(tenants).values():
            if len(value) == 36:
                assert value not in r.text, f"{route} leaked a B identifier"
        assert tenants["b"]["org"]["tenant_id"] not in r.text


@pytest.mark.parametrize("route", sorted(r for r, c in CONTROL_ROUTES.items() if c == "tenant"))
async def test_tenant_route_with_b_org_header(control: Any, tenants: dict[str, Any], route: str) -> None:
    """A's token claiming B's org → 404 (membership check), for every tenant route."""
    a = tenants["a"]
    r = await call(control.client, route, b_ids(tenants), control.auth(a["token"], tenants["b"]["org"]["id"]))
    assert r.status_code == 404, f"{route} → {r.status_code} {r.text[:200]}"


@pytest.mark.parametrize("route", sorted(r for r, c in CONTROL_ROUTES.items() if c == "staff"))
async def test_staff_routes_reject_customer_tokens(control: Any, tenants: dict[str, Any], route: str) -> None:
    a = tenants["a"]
    r = await call(control.client, route, b_ids(tenants), control.auth(a["token"], a["org"]["id"]))
    assert r.status_code == 403, f"{route} → {r.status_code}"


@pytest.mark.parametrize("route", sorted(r for r, c in CONTROL_ROUTES.items() if c == "public"))
async def test_public_routes_serve_no_tenant_data(control: Any, tenants: dict[str, Any], route: str) -> None:
    r = await call(control.client, route, {"token": "y" * 43}, {})
    assert r.status_code < 500
    for t in (tenants["a"], tenants["b"]):
        assert t["org"]["id"] not in r.text and t["org"]["tenant_id"] not in r.text


async def test_a_hook_reads_only_the_organisation_its_path_names(
    control: Any, tenants: dict[str, Any]
) -> None:
    """ADR-0127: B's source under A's organisation, or under B's own, is no hook (it takes none): the same 404,
    nothing of B's in it, nothing kept or signalled. ``services/control_api/tests/test_hooks.py`` checks two
    organisations' API sources that do take hooks."""
    a, b = tenants["a"], tenants["b"]
    before = len(control.state.workflows.signalled)
    for org_id in (a["org"]["id"], b["org"]["id"]):
        r = await control.client.post(
            f"/v1/hooks/shop/{org_id}/{b['upload']['source_id']}",
            content=b"{}",
            headers={"X-Shop-Signature": "ab" * 32},
        )
        assert r.status_code == 404
        assert b["org"]["tenant_id"] not in r.text
    assert len(control.state.workflows.signalled) == before


async def test_user_routes_do_not_leak_other_tenants(control: Any, tenants: dict[str, Any]) -> None:
    me = await control.client.get("/v1/me", headers=control.auth(tenants["a"]["token"]))
    assert {m["org_id"] for m in me.json()["memberships"]} == {tenants["a"]["org"]["id"]}
    accept = await control.client.post(
        f"/v1/invites/{'y' * 43}/accept", headers=control.auth(tenants["a"]["token"])
    )
    assert accept.status_code == 404


async def test_victim_objects_unchanged(control: Any, tenants: dict[str, Any]) -> None:
    b = tenants["b"]
    hb = control.auth(b["token"], b["org"]["id"])
    org = (await control.client.get(f"/v1/orgs/{b['org']['id']}", headers=hb)).json()
    assert org["name"] == "Tenant B Victim"
    team = (await control.client.get(f"/v1/orgs/{b['org']['id']}/members", headers=hb)).json()
    assert any(i["id"] == b["invite"]["id"] and i["status"] == "pending" for i in team["invites"])
    assert next(m for m in team["members"] if m["id"] == b["membership"]["id"])["status"] == "active"
    notes = (await control.client.get("/v1/notifications", headers=hb)).json()
    assert next(n for n in notes["items"] if n["id"] == b["notification"]["id"])["read_at"] is None
    assert not any(i["email"] == "intruder@example.test" for i in team["invites"])
    upload = (await control.client.get(f"/v1/uploads/{b['upload']['id']}", headers=hb)).json()
    assert upload["status"] == "uploading" and upload["filename"] == "b.csv"
    inbound = (await control.client.get("/v1/inbound-address", headers=hb)).json()
    assert inbound == b["inbound"], "B's e-mail-in address changed"
    sftp = (await control.client.get("/v1/sftp", headers=hb)).json()
    assert sftp["keys"] == [b["sftp_key"]], "B's SFTP keys changed"
    consent = (await control.client.get("/v1/consent", headers=hb)).json()
    assert consent["records"] == b["consent"]["records"], "B's consent changed"
    assert (await control.client.get("/v1/sources", headers=hb)).json() == b["sources"], "B's sources changed"
    run = (
        await control.client.get(f"/v1/sources/{b['upload']['source_id']}/runs/{b['run']}", headers=hb)
    ).json()
    assert run["status"] == "failed" and run["retryable"] is True, "B's run was retried"
    agents = (await control.client.get("/v1/bridge/agents", headers=hb)).json()
    assert [a["id"] for a in agents] == [b["agent"]], "B's Bridge Agent was revoked"
    case = (await control.client.get(f"/v1/mappings/{b['dataset'].dataset_id}/help", headers=hb)).json()
    assert (case["id"], case["status"]) == (b["help"]["id"], "open"), "B's concierge case changed"


async def test_each_tenant_decides_its_own_proposals_only(
    control: Any, data: Any, tenants: dict[str, Any]
) -> None:
    """Positive control for the decision route: A's own proposal is decided; B's is not found from A, and stays open
    with no decision."""
    a, b = tenants["a"], tenants["b"]
    ha, hb = control.auth(a["token"], a["org"]["id"]), control.auth(b["token"], b["org"]["id"])
    mine = await control.client.post(
        f"/v1/proposals/{a['proposal']}/decisions",
        json={"decision": "comment", "comment": "ours"},
        headers=ha,
    )
    assert mine.status_code == 200 and mine.json()["status"] == "open", mine.text
    theirs = await control.client.post(
        f"/v1/proposals/{b['proposal']}/decisions", json={"decision": "approve"}, headers=ha
    )
    assert theirs.status_code == 404, theirs.text
    run = (await data.client.get(f"/v1/results/runs/{b['tool_run']}", headers=hb)).json()
    (proposal,) = run["action_proposals"]
    assert (proposal["id"], proposal["status"], proposal["decisions"]) == (b["proposal"], "open", [])
    ours = (await data.client.get(f"/v1/results/runs/{a['tool_run']}", headers=ha)).json()
    assert [d["comment"] for d in ours["action_proposals"][0]["decisions"]] == ["ours"]


async def test_each_tenant_pins_its_own_insights_only(
    control: Any, data: Any, tenants: dict[str, Any]
) -> None:
    """Positive control for the pin routes: A's own insight is pinned and shows so in A's feed; B's is not found from
    A, and B's feed shows nothing pinned."""
    a, b = tenants["a"], tenants["b"]
    ha, hb = control.auth(a["token"], a["org"]["id"]), control.auth(b["token"], b["org"]["id"])
    mine = await control.client.put(f"/v1/insights/{a['insight']}/pin", headers=ha)
    assert mine.status_code == 200 and mine.json()["pinned"] is True, mine.text
    theirs = await control.client.put(f"/v1/insights/{b['insight']}/pin", headers=ha)
    assert theirs.status_code == 404, theirs.text
    pinned = (await data.client.get("/v1/insights", params={"pinned": "true"}, headers=ha)).json()
    assert [i["id"] for i in pinned["items"]] == [a["insight"]]
    assert (await data.client.get("/v1/insights", params={"pinned": "true"}, headers=hb)).json()[
        "items"
    ] == []
    one = (await data.client.get(f"/v1/insights/{b['insight']}", headers=hb)).json()
    assert one["pin"] is None
    assert (await data.client.get(f"/v1/insights/{b['insight']}", headers=ha)).status_code == 404


async def test_data_api_tenant_route(control: Any, data: Any, tenants: dict[str, Any]) -> None:
    a, b = tenants["a"], tenants["b"]
    mine = await data.client.get("/v1/tenant", headers=control.auth(a["token"], a["org"]["id"]))
    assert mine.status_code == 200, mine.text
    body = mine.json()
    assert body["database"] == a["org"]["tenant_id"]
    assert body["db_user"] == f"{a['org']['tenant_id']}_ro"
    assert "core" in body["schemas"] and body["cbm_version"] == CBM_VERSION
    theirs = await data.client.get("/v1/tenant", headers=control.auth(a["token"], b["org"]["id"]))
    assert theirs.status_code == 404
    assert (await data.client.get("/v1/tenant", headers=control.auth(a["token"]))).status_code == 400
    staff = control.tokens.staff("staff-x", ["staff_admin"])
    assert (
        await data.client.get("/v1/tenant", headers=control.auth(staff, a["org"]["id"]))
    ).status_code == 403
    assert (await data.client.get("/v1/tenant")).status_code == 401


@pytest.mark.parametrize("route", sorted(r for r, c in DATA_ROUTES.items() if c == "tenant"))
async def test_data_route_with_b_ids_under_a_org(
    control: Any, data: Any, tenants: dict[str, Any], route: str
) -> None:
    """data-api: A's token, A's org header, B's dataset and batch IDs (in the path, the query or the body) → never
    B's data."""
    a, ids = tenants["a"], b_ids(tenants)
    method, path = route.split(" ", 1)
    body = BODIES.get(route)
    reads_an_object = bool(set(re.findall(r"\{(\w+)\}", path)) - SELECTORS) or body is not None
    query = (
        {
            "batch_id": ids["batch_id"],
            "source_id": tenants["b"]["dataset"].source_id,
            "q": "secret",
            "filter": f"batch_id:eq:{ids['batch_id']}",
        }
        if not reads_an_object
        else {}
    )
    r = await data.client.request(
        method,
        fill(path, ids),
        params=query,
        json=body(ids) if callable(body) else body,
        headers=control.auth(a["token"], a["org"]["id"]),
    )
    if reads_an_object:
        assert r.status_code in (403, 404), f"{route} → {r.status_code} {r.text[:200]}"
    else:
        assert r.status_code == 200, f"{route} → {r.status_code} {r.text[:200]}"
    body = r.text.replace(
        fill(path, ids), ""
    )  # a problem's ``instance`` echoes the attacker's own request path
    document = tenants["b"]["document"]
    leaks = (
        ids["dataset_id"],
        ids["batch_id"],
        ids["record_id"],
        ids["review_id"],
        ids["spec_id"],
        ids["preview_id"],
        tenants["b"]["tps"],
        tenants["b"]["tool_run"],
        document.document_id,
        document.text_dataset_id,
        document.batch_id,
    )
    for value in (*leaks, tenants["b"]["org"]["tenant_id"], "merger"):
        assert value not in body, f"{route} leaked B data"
    assert not B_VALUE.search(body), f"{route} leaked B data"
    # B's column name and document word, as a word: the CBM's own field ``secret_value`` is not B's data.
    assert not re.search(r"secret", body, re.IGNORECASE), f"{route} leaked B data"


@pytest.mark.parametrize("route", sorted(r for r, c in DATA_ROUTES.items() if c == "tenant"))
async def test_data_route_with_b_org_header(
    control: Any, data: Any, tenants: dict[str, Any], route: str
) -> None:
    """data-api: A's token claiming B's org → 404 (membership check)."""
    a = tenants["a"]
    r = await call(data.client, route, b_ids(tenants), control.auth(a["token"], tenants["b"]["org"]["id"]))
    assert r.status_code == 404, f"{route} → {r.status_code} {r.text[:200]}"


async def test_a_forged_registry_row_cannot_read_another_tenants_bronze(
    control: Any, data: Any, s3_client: Any, tenants: dict[str, Any]
) -> None:
    """Defence in depth: even a row in A's own registry that points at B's Bronze is refused by the reader."""
    from dcs_common.ids import uuid7
    from dcs_common.tenant import TenantContext

    a, b = tenants["a"], tenants["b"]
    ctx = TenantContext(uuid.UUID(a["org"]["id"]), a["org"]["tenant_id"])
    forged = uuid7()
    async with registry_for(control, s3_client).tenant_db(ctx) as conn:
        await conn.execute(
            "INSERT INTO raw_registry.raw_dataset (id, batch_id, source_id, stream, name, bronze_uri, "
            "schema_snapshot, schema_hash, row_count) SELECT $1, batch_id, source_id, 'forged', 'Forged', $2, "
            "schema_snapshot, schema_hash, 3 FROM raw_registry.raw_dataset WHERE id = $3",
            forged,
            b["dataset"].bronze_uri,
            uuid.UUID(a["dataset"].dataset_id),
        )
    headers = control.auth(a["token"], a["org"]["id"])
    r = await data.client.get(f"/v1/datasets/{forged}/rows", headers=headers)
    assert r.status_code == 404 and not B_VALUE.search(r.text)
    mine = await data.client.get(f"/v1/datasets/{a['dataset'].dataset_id}/rows", headers=headers)
    assert mine.status_code == 200 and [row["values"] for row in mine.json()["rows"]] == [["a-1"], ["a-2"]]


async def test_victim_dataset_unchanged(control: Any, data: Any, tenants: dict[str, Any]) -> None:
    b = tenants["b"]
    hb = control.auth(b["token"], b["org"]["id"])
    detail = await data.client.get(f"/v1/datasets/{b['dataset'].dataset_id}", headers=hb)
    assert detail.status_code == 200 and detail.json()["status"] == "profiled"
    rows = (await data.client.get(f"/v1/datasets/{b['dataset'].dataset_id}/rows", headers=hb)).json()
    assert [row["values"] for row in rows["rows"]] == [["b-1"], ["b-2"], ["b-3"]]


async def test_each_tenant_searches_its_own_documents_only(
    control: Any, data: Any, tenants: dict[str, Any]
) -> None:
    """Positive control for the leak checks above: the words are there to be found, in their own tenant."""
    a, b = tenants["a"], tenants["b"]
    ha, hb = control.auth(a["token"], a["org"]["id"]), control.auth(b["token"], b["org"]["id"])
    theirs = (await data.client.get("/v1/documents/search", params={"q": "merger"}, headers=hb)).json()
    assert [h["document_id"] for h in theirs["hits"]] == [b["document"].document_id]
    mine = (await data.client.get("/v1/documents/search", params={"q": "minutes"}, headers=ha)).json()
    assert len(mine["hits"]) == 1 and mine["hits"][0]["document_id"] != b["document"].document_id
    assert (await data.client.get("/v1/documents/search", params={"q": "merger"}, headers=ha)).json()[
        "hits"
    ] == []


async def test_each_tenant_browses_its_own_core_only(
    control: Any, data: Any, tenants: dict[str, Any]
) -> None:
    """Positive control for the core routes: each tenant's person is there, in its own tenant only."""
    a, b = tenants["a"], tenants["b"]
    ha, hb = control.auth(a["token"], a["org"]["id"]), control.auth(b["token"], b["org"]["id"])
    for headers, own, other in ((ha, a, b), (hb, b, a)):
        page = (await data.client.get("/v1/core/person", headers=headers)).json()
        assert [i["id"] for i in page["items"]] == [own["person"]]
        mine = await data.client.get(f"/v1/core/person/{own['person']}", headers=headers)
        assert mine.status_code == 200
        theirs = await data.client.get(f"/v1/core/person/{other['person']}", headers=headers)
        assert theirs.status_code == 404


async def test_each_tenant_sees_its_own_review_items_only(
    control: Any, data: Any, tenants: dict[str, Any]
) -> None:
    """Positive control for the review routes: each tenant's item is listed and readable in its own tenant only."""
    a, b = tenants["a"], tenants["b"]
    ha, hb = control.auth(a["token"], a["org"]["id"]), control.auth(b["token"], b["org"]["id"])
    for headers, own, other in ((ha, a, b), (hb, b, a)):
        page = (await data.client.get("/v1/reviews", headers=headers)).json()
        assert [i["id"] for i in page["items"]] == [own["review"]]
        mine = await data.client.get(f"/v1/reviews/{own['review']}", headers=headers)
        assert mine.status_code == 200 and mine.json()["dataset_id"] == own["dataset"].dataset_id
        theirs = await data.client.get(f"/v1/reviews/{other['review']}", headers=headers)
        assert theirs.status_code == 404


async def test_each_tenant_reads_its_own_drp_only(control: Any, data: Any, tenants: dict[str, Any]) -> None:
    """Positive control for the DRP route: each tenant reads its own profile, never the other's."""
    a, b = tenants["a"], tenants["b"]
    for t, locations in ((a, 1), (b, 4)):
        r = await data.client.get("/v1/drp", headers=control.auth(t["token"], t["org"]["id"]))
        assert r.status_code == 200, r.text
        assert r.json()["drp"]["tenant_id"] == t["org"]["tenant_id"]
        assert r.json()["drp"]["business_signals"]["locations"] == locations


async def test_each_tenant_reads_its_own_mapping_versions_only(
    control: Any, data: Any, tenants: dict[str, Any]
) -> None:
    """Positive control for the Workbench routes: each tenant lists and opens its own version and types expressions
    against its own dataset; the other's dataset is not found, as a subject or as a lookup."""
    a, b = tenants["a"], tenants["b"]
    ha, hb = control.auth(a["token"], a["org"]["id"]), control.auth(b["token"], b["org"]["id"])
    for headers, own, other, column in ((ha, a, b, "item"), (hb, b, a, "secret")):
        mine, theirs = own["dataset"].dataset_id, other["dataset"].dataset_id
        page = (await data.client.get("/v1/mappings", headers=headers)).json()
        assert [i["id"] for i in page["items"]] == [own["spec"]]
        filtered = await data.client.get("/v1/mappings", params={"dataset_id": theirs}, headers=headers)
        assert filtered.status_code == 200 and filtered.json()["items"] == []
        bench = await data.client.get(f"/v1/mappings/{mine}", headers=headers)
        assert bench.status_code == 200 and bench.json()["selected"]["id"] == own["spec"]
        assert [c["name"] for c in bench.json()["dataset"]["columns"]] == [column]
        assert (await data.client.get(f"/v1/mappings/{theirs}", headers=headers)).status_code == 404
        typed = await data.client.post(
            "/v1/dsl/validate", json={"dataset_id": mine, "expr": f'col("{column}")'}, headers=headers
        )
        assert typed.status_code == 200 and typed.json()["valid"] is True
        lookup = await data.client.post(
            "/v1/dsl/validate",
            json={"dataset_id": mine, "expr": f'col("{column}")', "lookups": {"theirs": theirs}},
            headers=headers,
        )
        assert lookup.status_code == 422 and lookup.json()["type"].endswith("dsl-lookup")


async def test_each_tenant_edits_its_own_mappings_only(control: Any, tenants: dict[str, Any]) -> None:
    """Positive control for the edit route: each tenant's own dataset is found (the stand-in then answers a conflict,
    writing nothing); the other's is not."""
    a, b = tenants["a"], tenants["b"]
    ha, hb = control.auth(a["token"], a["org"]["id"]), control.auth(b["token"], b["org"]["id"])
    body = {
        "base_version": 1,
        "spec": {"target_entity": "person", "source_pk": 'col("x")', "fields": {}},
    }
    for headers, own, other in ((ha, a, b), (hb, b, a)):
        mine = await control.client.put(
            f"/v1/mappings/{own['dataset'].dataset_id}", json=body, headers=headers
        )
        assert mine.status_code == 409 and mine.json()["latest_version"] == 101, mine.text
        theirs = await control.client.put(
            f"/v1/mappings/{other['dataset'].dataset_id}", json=body, headers=headers
        )
        assert theirs.status_code == 404, theirs.text


async def test_each_tenant_asks_about_its_own_datasets_only(control: Any, tenants: dict[str, Any]) -> None:
    """Positive control for the help route: each tenant asks about its own dataset; the other's is not found, opens
    nothing and its request is not readable."""
    a, b = tenants["a"], tenants["b"]
    ha, hb = control.auth(a["token"], a["org"]["id"]), control.auth(b["token"], b["org"]["id"])
    for headers, own, other in ((ha, a, b), (hb, b, a)):
        theirs = await control.client.post(
            f"/v1/mappings/{other['dataset'].dataset_id}/help", json={"reason": "other"}, headers=headers
        )
        assert theirs.status_code == 404, theirs.text
        read = await control.client.get(f"/v1/mappings/{other['dataset'].dataset_id}/help", headers=headers)
        assert read.status_code == 404, read.text
        mine = await control.client.post(
            f"/v1/mappings/{own['dataset'].dataset_id}/help", json={"reason": "other"}, headers=headers
        )
        assert mine.status_code == 200, mine.text
        assert mine.json()["created"] is (own is a)  # B's request was open already: the same case comes back
    assert mine.json()["id"] == b["help"]["id"]


async def test_each_tenant_decides_its_own_mapping_versions_only(
    control: Any, tenants: dict[str, Any]
) -> None:
    """Positive control for the decision route: each owner decides its own version; the other's is not found and
    stays a draft."""
    a, b = tenants["a"], tenants["b"]
    ha, hb = control.auth(a["token"], a["org"]["id"]), control.auth(b["token"], b["org"]["id"])
    for headers, own, other, decision in ((ha, a, b, "accept"), (hb, b, a, "reject")):
        theirs = await control.client.post(
            f"/v1/mappings/{other['spec']}/decision", json={"decision": decision}, headers=headers
        )
        assert theirs.status_code == 404, theirs.text
        mine = await control.client.post(
            f"/v1/mappings/{own['spec']}/decision", json={"decision": decision}, headers=headers
        )
        assert mine.status_code == 200, mine.text
        assert mine.json()["status"] == {"accept": "ACCEPTED", "reject": "REJECTED"}[decision]


async def test_each_tenant_dry_runs_and_reads_its_own_previews_only(
    control: Any, data: Any, tenants: dict[str, Any]
) -> None:
    """Positive control for the live dry run (ADR-0073): each owner dry-runs its own dataset and reads the preview;
    the other's dataset is not found, and so is the other's preview, even under the preview's own dataset."""
    a, b = tenants["a"], tenants["b"]
    ha, hb = control.auth(a["token"], a["org"]["id"]), control.auth(b["token"], b["org"]["id"])
    body = {"spec": {"target_entity": "person", "source_pk": 'col("x")', "fields": {}}}
    previews = {}
    for headers, own, other in ((ha, a, b), (hb, b, a)):
        mine, theirs = own["dataset"].dataset_id, other["dataset"].dataset_id
        ran = await control.client.post(f"/v1/mappings/{mine}/dry-run", json=body, headers=headers)
        assert ran.status_code == 200, ran.text
        previews[mine] = ran.json()["preview_id"]
        shown = await data.client.get(f"/v1/mappings/{mine}/previews/{previews[mine]}", headers=headers)
        assert shown.status_code == 200 and shown.json()["rows"][0]["before"] == {"x": "own"}
        refused = await control.client.post(f"/v1/mappings/{theirs}/dry-run", json=body, headers=headers)
        assert refused.status_code == 404, refused.text
    for headers, other in ((ha, b), (hb, a)):
        theirs = other["dataset"].dataset_id
        r = await data.client.get(f"/v1/mappings/{theirs}/previews/{previews[theirs]}", headers=headers)
        assert r.status_code == 404 and not B_VALUE.search(r.text)
    seeded = await data.client.get(
        f"/v1/mappings/{b['dataset'].dataset_id}/previews/{b['preview']}", headers=hb
    )
    assert seeded.status_code == 200 and seeded.json()["rows"][0]["before"] == {"secret": "b-1"}


async def test_each_tenant_reads_its_own_pipeline_and_replays_it_only(
    control: Any, data: Any, s3_client: Any, tenants: dict[str, Any]
) -> None:
    """Positive control for the TPS routes (ADR-0074): each tenant lists and opens its own version only; a replay
    naming B's version and batch is started for A's tenant, whose database has neither, so the worker refuses it."""
    from dcs_common.tenant import TenantContext
    from dcs_contracts.workflows import REPLAY_WORKFLOW
    from dcs_transform import TransformError, replay

    a, b = tenants["a"], tenants["b"]
    ha, hb = control.auth(a["token"], a["org"]["id"]), control.auth(b["token"], b["org"]["id"])
    for headers, own, other in ((ha, "1.0.0", B_TPS), (hb, B_TPS, "1.0.0")):
        page = (await data.client.get("/v1/tps", headers=headers)).json()
        assert [i["version"] for i in page["items"]] == [own]
        assert (await data.client.get(f"/v1/tps/{own}", headers=headers)).status_code == 200
        assert (await data.client.get(f"/v1/tps/{other}", headers=headers)).status_code == 404
    shown = (await data.client.get(f"/v1/tps/{B_TPS}", headers=hb)).json()
    assert shown["hash"] == b["tps"] and shown["tps"]["datasets"][0]["dataset_id"] == b["dataset"].dataset_id

    body = {"tps_version": B_TPS, "from_batch": b["dataset"].batch_id}
    r = await control.client.post("/v1/tps/replay", json=body, headers=ha)
    assert r.status_code == 202, r.text
    workflow, arg, _, _ = control.state.workflows.started[-1]
    assert workflow == REPLAY_WORKFLOW and (arg.org_id, arg.tenant_id) == (
        a["org"]["id"],
        a["org"]["tenant_id"],
    )
    ctx = TenantContext(uuid.UUID(arg.org_id), arg.tenant_id)
    async with registry_for(control, s3_client).tenant_db(
        ctx
    ) as conn:  # what the worker's replay finds there
        for version, batch in ((None, b["dataset"].batch_id), (B_TPS, None)):
            with pytest.raises(TransformError) as refused:
                async with conn.transaction():
                    await replay.begin(
                        conn, actor=arg.actor, version=version, from_batch=uuid.UUID(batch) if batch else None
                    )
            assert refused.value.problems in (["no such batch"], [f"no TPS version {B_TPS}"])


async def test_a_tool_run_is_the_callers_tenants(
    control: Any, data: Any, tenants: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """P3-T8a1: a runnable tool, started by A, runs for A's organisation and tenant; claiming B's organisation starts
    nothing, and A's run list never holds B's run. P3-T6b: B's toolkit never entitles A."""
    import copy
    import json
    from pathlib import Path

    from control_api import oci_testing as ot
    from control_api.testing import publish, seed_activation
    from dcs_common.tenant import TenantContext
    from dcs_contracts.workflows import TOOL_RUN_WORKFLOW

    root = Path(__file__).resolve().parents[2]
    doc = json.loads((root / "contracts" / "examples" / "tool_manifest.v1.json").read_text(encoding="utf-8"))
    tool_id = f"iso{uuid.uuid4().hex[:8]}.revenue"
    doc = copy.deepcopy(doc) | {"id": tool_id}
    fake = ot.FakeRegistry()
    monkeypatch.setattr(control.state, "tool_registry_transport", fake.transport())
    digest = fake.add(f"tools/{tool_id}", ot.tool_image(doc))
    staff = control.auth(control.tokens.staff("staff_ops-iso", ["staff_ops"], mfa=True))
    imported = await control.client.post(
        "/v1/admin/registry/tools", json={"repository": f"tools/{tool_id}", "digest": digest}, headers=staff
    )
    assert imported.status_code in (200, 201), imported.text
    await publish(control, tool_id, doc["version"])  # only a published version runs (ADR-0112)
    a, b = tenants["a"], tenants["b"]
    before = len(control.state.workflows.started)
    await seed_activation(control.state.db, b["org"]["id"], tool_id, "0.1")  # in B's toolkit only
    await control.state.entitlements.forget(TenantContext(uuid.UUID(b["org"]["id"]), b["org"]["tenant_id"]))
    not_a = await control.client.post(
        f"/v1/tools/{tool_id}/runs", json={}, headers=control.auth(a["token"], a["org"]["id"])
    )
    assert not_a.status_code == 409 and not_a.json()["reason"] == "not_activated", not_a.text
    claimed = await control.client.post(
        f"/v1/tools/{tool_id}/runs", json={}, headers=control.auth(a["token"], b["org"]["id"])
    )
    assert claimed.status_code == 404 and len(control.state.workflows.started) == before
    await seed_activation(control.state.db, a["org"]["id"], tool_id, "0.1")
    await control.state.entitlements.forget(TenantContext(uuid.UUID(a["org"]["id"]), a["org"]["tenant_id"]))
    r = await control.client.post(
        f"/v1/tools/{tool_id}/runs", json={}, headers=control.auth(a["token"], a["org"]["id"])
    )
    assert r.status_code == 202, r.text
    workflow, arg, workflow_id, _ = control.state.workflows.started[-1]
    assert workflow == TOOL_RUN_WORKFLOW and (arg.org_id, arg.tenant_id) == (
        a["org"]["id"],
        a["org"]["tenant_id"],
    )
    assert workflow_id == f"wf:tool-run:{a['org']['tenant_id']}:{r.json()['run_id']}"
    assert b["org"]["tenant_id"] not in workflow_id
    listed = await data.client.get(
        "/v1/tools/ref.revenue_by_month/runs", headers=control.auth(a["token"], a["org"]["id"])
    )
    assert listed.status_code == 200 and len(listed.json()["items"]) == 1  # A's own run, never B's
    assert b["tool_run"] not in listed.text
    mine = listed.json()["items"][0]["id"]
    assert (
        await data.client.get(f"/v1/results/runs/{mine}", headers=control.auth(a["token"], a["org"]["id"]))
    ).json()["insights"][0]["title"] == "Our revenue"


async def test_each_tenant_is_assessed_and_reads_its_own_recommendation_only(
    control: Any, tenants: dict[str, Any]
) -> None:
    """P3-T5b1: an assessment is asked for and kept for the caller's organisation only, the activity refuses A's
    organisation with B's tenant, and A's recommendation never holds B's (B's DRP differs from A's)."""
    from sqlalchemy import select
    from temporalio.exceptions import ApplicationError

    from control_api import toolkit
    from control_api.models import ToolkitRecommendation
    from dcs_contracts.workflows import ASSESSMENT_WORKFLOW, AssessInput, AssessmentInput

    a, b = tenants["a"], tenants["b"]
    ha = control.auth(a["token"], a["org"]["id"])
    asked = await control.client.post("/v1/assessments", headers=ha)
    assert asked.status_code == 202, asked.text
    assert control.state.workflows.signalled[-1][:3] == (
        ASSESSMENT_WORKFLOW,
        AssessmentInput(a["org"]["id"], a["org"]["tenant_id"]),
        f"wf:assessment:{a['org']['tenant_id']}:toolkit",
    )
    acts = toolkit.AssessmentActivities(
        control.settings,
        control.state.db,
        control.state.workflows.activities.vault,
        None,
        control.state.config,
    )
    with pytest.raises(ApplicationError) as refused:
        await acts.assess(AssessInput(a["org"]["id"], b["org"]["tenant_id"], ["person"]))
    assert refused.value.type == toolkit.REFUSED
    await acts.assess(AssessInput(b["org"]["id"], b["org"]["tenant_id"], ["person"]))
    await acts.assess(AssessInput(a["org"]["id"], a["org"]["tenant_id"], ["person"]))
    latest: dict[str, ToolkitRecommendation] = {}
    async with control.state.db.platform_tx() as s:
        for side in (a, b):
            latest[side["org"]["id"]] = (
                await s.scalars(
                    select(ToolkitRecommendation)
                    .where(ToolkitRecommendation.org_id == uuid.UUID(side["org"]["id"]))
                    .order_by(ToolkitRecommendation.version.desc())
                    .limit(1)
                )
            ).one()
    mine, theirs = latest[a["org"]["id"]], latest[b["org"]["id"]]
    assert mine.drp_hash and theirs.drp_hash and mine.drp_hash != theirs.drp_hash
    r = await control.client.get("/v1/toolkit/recommendation", headers=ha)
    assert r.status_code == 200 and r.json()["drp_hash"] == mine.drp_hash, r.text
    assert theirs.drp_hash not in r.text
    assert b["org"]["id"] not in r.text and b["org"]["tenant_id"] not in r.text


async def test_each_tenant_reads_and_changes_its_own_toolkit_only(
    control: Any, tenants: dict[str, Any]
) -> None:
    """P3-T6a: B's activation never shows in A's toolkit, and A activating the same tool for A leaves B's alone."""
    import copy
    import json
    from datetime import UTC, datetime
    from pathlib import Path

    from sqlalchemy import select

    from control_api import oci_testing as ot
    from control_api.models import ToolActivation
    from dcs_common.ids import uuid7

    root = Path(__file__).resolve().parents[2]
    doc = json.loads((root / "contracts" / "examples" / "tool_manifest.v1.json").read_text(encoding="utf-8"))
    tool_id = f"iso{uuid.uuid4().hex[:8]}.toolkit"
    fake = ot.FakeRegistry()
    staff = control.auth(control.tokens.staff("staff_ops-iso", ["staff_ops"], mfa=True))
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(control.state, "tool_registry_transport", fake.transport())
        digest = fake.add(f"tools/{tool_id}", ot.tool_image(copy.deepcopy(doc) | {"id": tool_id}))
        imported = await control.client.post(
            "/v1/admin/registry/tools",
            json={"repository": f"tools/{tool_id}", "digest": digest},
            headers=staff,
        )
    assert imported.status_code in (200, 201), imported.text
    a, b = tenants["a"], tenants["b"]
    now = datetime.now(UTC)
    async with control.state.db.platform_tx() as s:
        s.add(
            ToolActivation(
                id=uuid7(),
                org_id=uuid.UUID(b["org"]["id"]),
                tool_id=tool_id,
                pinned_version="9.9",
                tier="PRIMARY",
                status="active",
                recommendation_version=1,
                activated_by="user:b",
                activated_at=now,
                updated_at=now,
            )
        )
    ha = control.auth(a["token"], a["org"]["id"])
    listed = await control.client.get("/v1/toolkit/activations", headers=ha)
    assert listed.status_code == 200, listed.text
    page = listed.json()  # A's own toolkit may hold tools other tests activated for A
    assert tool_id not in listed.text and all(i["pinned_version"] != "9.9" for i in page["items"])
    assert page["primary_used"] == sum(i["tier"] == "PRIMARY" for i in page["items"])
    tried = await control.client.post("/v1/toolkit/activate", json={"tool_id": tool_id}, headers=ha)
    assert tried.status_code in (404, 409), tried.text  # not in A's recommendation, or A has none
    claimed = await control.client.post(
        "/v1/toolkit/activate", json={"tool_id": tool_id}, headers=control.auth(a["token"], b["org"]["id"])
    )
    assert claimed.status_code == 404
    async with control.state.db.platform_tx() as s:
        rows = (await s.scalars(select(ToolActivation).where(ToolActivation.tool_id == tool_id))).all()
    assert [(str(r.org_id), r.pinned_version, r.activated_by) for r in rows] == [
        (b["org"]["id"], "9.9", "user:b")
    ]


async def test_each_tenant_plans_and_reads_its_own_acquisition_plan_only(
    control: Any, tenants: dict[str, Any]
) -> None:
    """P4-T3a: B's plan never shows in A's, and A's list replaces A's plan alone."""
    a, b = tenants["a"], tenants["b"]

    async def plan(t: dict[str, Any], name: str) -> set[str]:
        r = await control.client.post(
            "/v1/acquisition-plan",
            json={"tools": [{"name": name}]},
            headers=control.auth(t["token"], t["org"]["id"]),
        )
        assert r.status_code == 200, r.text
        return {i["id"] for i in r.json()["items"]}

    async def read(t: dict[str, Any]) -> set[str]:
        r = await control.client.get("/v1/acquisition-plan", headers=control.auth(t["token"], t["org"]["id"]))
        assert r.status_code == 200, r.text
        return {i["id"] for i in r.json()["items"]}

    b_items = await plan(b, "B's own ledger")
    assert not b_items & await read(a)
    a_items = await plan(a, "A's own till")
    assert await read(b) == b_items and not a_items & b_items

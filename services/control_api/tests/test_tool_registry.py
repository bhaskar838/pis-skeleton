"""M-09's tool registry API (P3-T2a, ADR-0085) on a real Control DB: import by digest, immutable versions, the
manifest checked against the contract and the CBM, cosign signatures by the panel's key (P3-T2b1, ADR-0110), the
contract test each import starts (P3-T2b2a, ADR-0111), publishing and testing again (P3-T2b2b, ADR-0112), retiring
versions and tools, registry failures, who may do
what, the platform audit chain. Most tests serve images from memory; the last ones push to a real Distribution
registry (``registry:2``) and import from it.
"""

from __future__ import annotations

import copy
import json
import os
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from sqlalchemy import select, update

from control_api import cosign, testing, tool_registry
from control_api import cosign_testing as cs
from control_api import oci_testing as ot
from control_api.audit import Actor
from control_api.contract_tests import keep_report
from control_api.models import AuditEvent, Tool, ToolVersion
from control_api.testing import passed_cases
from control_api.tool_registry import SIGNING_KEY, semver_key
from dcs_contracts.contract_test import SUITE_VERSION
from dcs_contracts.workflows import (
    ASSESS_ALL_WORKFLOW,
    CONTRACT_TEST_WORKFLOW,
    TOOL_SCHEDULES_WORKFLOW,
    TOOLS_TASK_QUEUE,
    ContractTestInput,
    contract_test_id,
)

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[3]
EXAMPLE = json.loads((ROOT / "contracts" / "examples" / "tool_manifest.v1.json").read_text(encoding="utf-8"))
REGISTRY_IMAGE = os.environ.get("DCS_TEST_REGISTRY_IMAGE", "registry:2")
URL = "/v1/admin/registry/tools"
SIGNED_BY = cosign.fingerprint(cs.TEST_KEY.public_key())
ASKED = [ASSESS_ALL_WORKFLOW, TOOL_SCHEDULES_WORKFLOW]  # every organisation's assessment and schedules


def staff(control: Any, role: str = "staff_ops", *, mfa: bool = True) -> dict[str, str]:
    headers: dict[str, str] = control.auth(control.tokens.staff(f"{role}-m09", [role], mfa=mfa))
    return headers


def manifest(tool_id: str, version: str = "1.0.0", **changes: Any) -> dict[str, Any]:
    doc: dict[str, Any] = copy.deepcopy(EXAMPLE)
    doc.update(id=tool_id, version=version, **changes)
    return doc


def new_id() -> str:
    return f"t{uuid.uuid4().hex[:10]}.revenue"


@pytest.fixture
def registry(control: Any, monkeypatch: pytest.MonkeyPatch) -> ot.FakeRegistry:
    fake = ot.FakeRegistry()
    monkeypatch.setattr(control.state, "tool_registry_transport", fake.transport())
    return fake


async def imported(control: Any, registry: ot.FakeRegistry, doc: Any, **kw: Any) -> httpx.Response:
    repository = f"tools/{doc['id'] if isinstance(doc, dict) and 'id' in doc else 'x'}"
    digest = registry.add(repository, ot.tool_image(doc, **kw))
    r: httpx.Response = await control.client.post(
        URL, json={"repository": repository, "digest": digest}, headers=staff(control)
    )
    return r


async def test_staff_import_a_version_once_and_read_it_back(control: Any, registry: ot.FakeRegistry) -> None:
    tool_id = new_id()
    doc = manifest(tool_id)
    repository = f"tools/{tool_id}"
    img = ot.tool_image(doc, env=["DCS_TOOL_MODULE=x", "TOKEN=not-kept"])
    digest = registry.add(repository, img)
    before = len(control.state.workflows.started)

    r = await control.client.post(
        URL, json={"repository": repository, "digest": digest}, headers=staff(control)
    )
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["created"] is True and body["tool_id"] == tool_id and body["version"] == "1.0.0"
    assert (body["status"], body["repository"], body["image_digest"]) == ("imported", repository, digest)
    assert body["eri_version"] == "1.0" and body["manifest"] == doc
    assert body["image"]["env_names"] == ["DCS_TOOL_MODULE", "TOKEN"] and "not-kept" not in r.text
    assert body["image"]["user"] == "10001:10001" and body["image"]["platform"] == "linux/amd64"
    assert body["imported_by"] == "staff_ops-m09@dcs.example"

    again = await control.client.post(
        URL, json={"repository": repository, "digest": digest}, headers=staff(control)
    )
    assert again.status_code == 200 and again.json()["created"] is False and again.json()["id"] == body["id"]
    manifests = [p for p in registry.requests if "/manifests/" in p]
    assert manifests == [
        f"/v2/{repository}/manifests/{cosign.signature_tag(digest)}",
        f"/v2/{repository}/manifests/{digest}",
    ]
    assert body["image"]["signed_by"] == SIGNED_BY  # the signature first; a known digest is not read again
    tested = [s for s in control.state.workflows.started[before:] if s[0] == CONTRACT_TEST_WORKFLOW]
    assert tested == [  # once, for the new version (ADR-0111)
        (
            CONTRACT_TEST_WORKFLOW,
            ContractTestInput(tool_id, "1.0.0"),
            contract_test_id(tool_id, "1.0.0"),
            TOOLS_TASK_QUEUE,
        )
    ]

    listed = (await control.client.get(URL, headers=staff(control, "staff_support"))).json()["items"]
    row = next(t for t in listed if t["id"] == tool_id)
    assert row["name"] == doc["name"] and row["category"] == doc["category"] and row["kind"] == doc["kind"]
    assert (row["newest_version"], row["latest_version"], row["version_count"]) == ("1.0.0", None, 1)

    detail = (await control.client.get(f"{URL}/{tool_id}", headers=staff(control, "staff_support"))).json()
    assert [v["version"] for v in detail["versions"]] == ["1.0.0"] and "manifest" not in detail["versions"][0]
    one = await control.client.get(f"{URL}/{tool_id}/versions/1.0.0", headers=staff(control, "staff_support"))
    assert one.status_code == 200 and one.json()["manifest"] == doc

    async with control.state.db.platform_tx() as s:
        events = (
            await s.scalars(
                select(AuditEvent).where(
                    AuditEvent.target_type == "tool_version", AuditEvent.target_id == f"{tool_id}@1.0.0"
                )
            )
        ).all()
    assert len(events) == 1 and events[0].org_id is None and events[0].action == "tool.version_imported"
    assert events[0].details == {
        "tool_id": tool_id,
        "version": "1.0.0",
        "repository": repository,
        "digest": digest,
        "eri_version": "1.0",
        "signed_by": SIGNED_BY,
    }


async def test_an_import_stands_when_its_contract_test_cannot_start(
    control: Any, registry: ot.FakeRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def down(*args: Any, **kwargs: Any) -> str:
        raise RuntimeError("temporal is down")

    monkeypatch.setattr(control.state.workflows, "start", down)
    tool_id = new_id()
    r = await imported(control, registry, manifest(tool_id))
    assert r.status_code == 201 and r.json()["status"] == "imported" and r.json()["contract_test"] is None
    assert await tool_registry.run_contract_test(control.state.workflows, tool_id, "1.0.0") is False


async def test_a_version_never_changes(control: Any, registry: ot.FakeRegistry) -> None:
    tool_id = new_id()
    first = await imported(control, registry, manifest(tool_id))
    assert first.status_code == 201
    other = await imported(
        control, registry, manifest(tool_id, description="Another build of the same version.")
    )
    assert other.status_code == 409 and other.json()["type"].endswith("/version-exists")
    assert "never changes" in other.json()["detail"]


async def test_the_newest_version_names_the_tool(control: Any, registry: ot.FakeRegistry) -> None:
    tool_id = new_id()
    for version, name in (
        ("1.2.0", "Revenue v1.2"),
        ("2.0.0-rc.1", "Revenue rc"),
        ("1.10.0", "Revenue v1.10"),
    ):
        r = await imported(control, registry, manifest(tool_id, version, name=name))
        assert r.status_code == 201, r.text
    async with control.state.db.platform_tx() as s:
        tool = await s.get(Tool, tool_id)
    assert tool is not None and tool.name == "Revenue rc"  # 2.0.0-rc.1 is above every 1.x
    assert (
        await imported(control, registry, manifest(tool_id, "2.0.0", name="Revenue v2"))
    ).status_code == 201
    assert (
        await imported(control, registry, manifest(tool_id, "1.11.0", name="Old line"))
    ).status_code == 201
    detail = (await control.client.get(f"{URL}/{tool_id}", headers=staff(control))).json()
    assert (
        detail["name"] == "Revenue v2"
        and detail["newest_version"] == "2.0.0"
        and detail["version_count"] == 5
    )
    assert [v["version"] for v in detail["versions"]] == ["2.0.0", "2.0.0-rc.1", "1.11.0", "1.10.0", "1.2.0"]


@pytest.mark.parametrize(
    ("change", "slug", "errors"),
    [
        ({"reads": ["engine_api_v1.no_such_view"]}, "manifest-invalid", ["/reads/0: unknown view"]),
        ({"kind": "miner"}, "manifest-invalid", None),
        ({"eri_version": "2.0"}, "eri-unsupported", None),
    ],
)
async def test_a_manifest_must_keep_to_the_contract_the_cbm_and_the_eri(
    control: Any, registry: ot.FakeRegistry, change: dict[str, Any], slug: str, errors: list[str] | None
) -> None:
    tool_id = new_id()
    r = await imported(control, registry, manifest(tool_id, **change))
    assert r.status_code == 422 and r.json()["type"].endswith(f"/{slug}"), r.text
    if errors is not None:
        assert r.json()["errors"] == errors
    assert (await control.client.get(f"{URL}/{tool_id}", headers=staff(control))).status_code == 404


async def test_an_image_that_cannot_be_a_tool_says_why(control: Any, registry: ot.FakeRegistry) -> None:
    r = await imported(control, registry, None, raw=b"{broken")
    assert r.status_code == 422 and r.json()["type"].endswith("/image-rejected")
    assert r.json()["detail"] == "The image cannot be a tool: /dcs/manifest.json is not JSON."
    missing = await control.client.post(
        URL, json={"repository": "tools/nothing", "digest": "sha256:" + "b" * 64}, headers=staff(control)
    )
    assert missing.status_code == 422 and missing.json()["type"].endswith("/image-not-signed")
    assert missing.json()["detail"] == "The image is refused: no cosign signature is in the registry."
    registry.add("tools/nothing", ot.tool_image(manifest(new_id())))
    signed_only = "sha256:" + "b" * 64
    cs.sign(registry, "tools/nothing", signed_only)  # a signature for an image the registry does not have
    gone = await control.client.post(
        URL, json={"repository": "tools/nothing", "digest": signed_only}, headers=staff(control)
    )
    assert (
        gone.status_code == 422
        and gone.json()["detail"] == "The image cannot be a tool: not in the registry."
    )
    tag = await control.client.post(
        URL, json={"repository": "tools/x", "digest": "sha256:" + "Z" * 64}, headers=staff(control)
    )
    assert tag.status_code == 422 and tag.json()["type"].endswith("/invalid-image-reference")
    loose = await control.client.post(
        URL,
        json={"repository": "tools/x", "digest": "sha256:" + "a" * 64, "tag": "latest"},
        headers=staff(control),
    )
    assert loose.status_code == 422


async def test_registry_failures_answer_502(control: Any, registry: ot.FakeRegistry) -> None:
    registry.fail = 503
    r = await control.client.post(
        URL, json={"repository": "tools/x", "digest": "sha256:" + "c" * 64}, headers=staff(control)
    )
    assert r.status_code == 502 and r.json()["type"].endswith("/tool-registry-unavailable")
    assert "registry says no" not in r.text


async def test_who_may_read_and_import(control: Any, registry: ot.FakeRegistry) -> None:
    body = {"repository": "tools/x", "digest": "sha256:" + "d" * 64}
    support = await control.client.post(URL, json=body, headers=staff(control, "staff_support"))
    assert support.status_code == 403  # support reads the registry, ops imports
    assert (await control.client.get(URL, headers=staff(control, "staff_support"))).status_code == 200
    no_mfa = await control.client.get(URL, headers=staff(control, "staff_admin", mfa=False))
    assert no_mfa.status_code == 403
    token, _ = await control.user(mfa=True)
    assert (await control.client.get(URL, headers=control.auth(token))).status_code == 403
    assert (await control.client.post(URL, json=body, headers=control.auth(token))).status_code == 403
    assert (await control.client.get(URL)).status_code == 401
    assert registry.requests == []


async def test_unknown_tools_and_versions_are_404(control: Any) -> None:
    h = staff(control)
    assert (await control.client.get(f"{URL}/{new_id()}", headers=h)).status_code == 404
    assert (await control.client.get(f"{URL}/{new_id()}/versions/1.0.0", headers=h)).status_code == 404
    assert (await control.client.get(f"{URL}/Not-An-Id", headers=h)).status_code == 422


async def test_production_reaches_the_registry_over_https_only(
    control: Any, registry: ot.FakeRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    prod = control.state.settings.model_copy(
        update={"env": "prod", "tool_registry_url": "http://registry:5000"}
    )
    monkeypatch.setattr(control.state, "settings", prod)
    r = await imported(control, registry, manifest(new_id()))
    assert r.status_code == 503 and r.json()["type"].endswith("/tool-registry-not-https")
    assert registry.requests == []


# ------------------------------------------------------------------------------------- signatures (ADR-0110)
@pytest.fixture
async def panel(control: Any) -> Any:
    actor = Actor.system("test")
    touched: list[str] = []

    async def set_value(key: str, value: Any) -> None:
        touched.append(key)
        await control.state.config.set(key, value, actor=actor)

    yield set_value
    for key in touched:
        await control.state.config.reset(key, actor=actor)


async def test_an_unsigned_image_is_refused(control: Any, registry: ot.FakeRegistry) -> None:
    registry.unsigned = True
    tool_id = new_id()
    r = await imported(control, registry, manifest(tool_id))
    assert r.status_code == 422 and r.json()["type"].endswith("/image-not-signed"), r.text
    assert r.json()["detail"] == "The image is refused: no cosign signature is in the registry."
    assert [
        p for p in registry.requests if "/blobs/" in p
    ] == []  # no layer is read before the signature verifies
    assert (await control.client.get(f"{URL}/{tool_id}", headers=staff(control))).status_code == 404


@pytest.mark.parametrize(
    "signing",
    [
        {"keys": (ec.derive_private_key(0x0BAD_C0DE, ec.SECP384R1()),)},  # another environment's key
        {"reference": "tools/another-tool"},  # a signature for another repository
        {"claims": cosign.payload("tools/x", "sha256:" + "e" * 64)},  # another image's signature
    ],
)
async def test_a_signature_that_does_not_verify_is_refused(
    control: Any, registry: ot.FakeRegistry, signing: dict[str, Any]
) -> None:
    registry.unsigned = True
    tool_id = new_id()
    repository = f"tools/{tool_id}"
    digest = registry.add(repository, ot.tool_image(manifest(tool_id)))
    cs.sign(registry, repository, digest, **signing)
    r = await control.client.post(
        URL, json={"repository": repository, "digest": digest}, headers=staff(control)
    )
    assert r.status_code == 422 and r.json()["type"].endswith("/image-not-signed"), r.text
    assert (
        r.json()["detail"]
        == "The image is refused: none of its signatures verifies with this environment's key."
    )


async def test_the_panels_key_is_the_one_trusted(control: Any, registry: ot.FakeRegistry, panel: Any) -> None:
    mine = ec.generate_private_key(ec.SECP256R1())  # a key cosign generate-key-pair made
    await panel(SIGNING_KEY, cs.public_pem(mine).replace("\n", ""))  # cosign.pub, pasted in one line
    signed_by_test_key = await imported(control, registry, manifest(new_id()))
    assert signed_by_test_key.status_code == 422  # the deployment's key no longer counts

    registry.unsigned = True
    tool_id = new_id()
    repository = f"tools/{tool_id}"
    digest = registry.add(repository, ot.tool_image(manifest(tool_id)))
    cs.sign(registry, repository, digest, (mine,))
    r = await control.client.post(
        URL, json={"repository": repository, "digest": digest}, headers=staff(control)
    )
    assert r.status_code == 201, r.text
    assert r.json()["image"]["signed_by"] == cosign.fingerprint(mine.public_key())


async def test_without_a_key_nothing_is_imported(control: Any, registry: ot.FakeRegistry, panel: Any) -> None:
    await panel(SIGNING_KEY, "")
    r = await imported(control, registry, manifest(new_id()))
    assert r.status_code == 503 and r.json()["type"].endswith("/tool-signing-key-missing"), r.text
    assert registry.requests == []


# ------------------------------------------------------------------------------------- retiring (ADR-0110 §4)
async def publish(control: Any, tool_id: str, *versions: str) -> None:
    """Publishes the versions as staff do once their contract tests passed (ADR-0112)."""
    for version in versions:
        await testing.publish(control, tool_id, version)


BEFORE_RETIRING = ("tool.version_imported", "tool.contract_tested", "tool.version_published")


async def audits(control: Any, *targets: str) -> list[AuditEvent]:
    """What retiring audited: the import, the contract test and publishing left out."""
    async with control.state.db.platform_tx() as s:
        found = (await s.scalars(select(AuditEvent).where(AuditEvent.target_id.in_(targets)))).all()
    return [e for e in found if e.action not in BEFORE_RETIRING]


async def logged(control: Any, target: str, action: str) -> list[AuditEvent]:
    async with control.state.db.platform_tx() as s:
        found = await s.scalars(
            select(AuditEvent)
            .where(AuditEvent.target_id == target, AuditEvent.action == action)
            .order_by(AuditEvent.id)
        )
        return list(found.all())


async def latest(control: Any, tool_id: str) -> str | None:
    found: str | None = (await control.client.get(f"{URL}/{tool_id}", headers=staff(control))).json()[
        "latest_version"
    ]
    return found


async def test_publishing_a_version_whose_contract_test_passed(
    control: Any, registry: ot.FakeRegistry
) -> None:
    tool_id = new_id()
    for version in ("1.0.0", "1.1.0-rc.1", "1.1.0"):
        assert (await imported(control, registry, manifest(tool_id, version))).status_code == 201
    path = f"{URL}/{tool_id}/versions/1.0.0/publish"
    untested = await control.client.post(path, headers=staff(control))
    assert untested.status_code == 409 and untested.json()["type"].endswith("/contract-test-not-passed")
    assert await keep_report(control.state.db, tool_id, "1.0.0", passed_cases()) is False  # type: ignore[arg-type]
    before = len(control.state.workflows.signalled)

    r = await control.client.post(path, headers=staff(control))
    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["status"], body["contract_test"]["passed"]) == ("published", True) and body["published_at"]
    assert [w for w, *_ in control.state.workflows.signalled[before:]] == ASKED  # offered to everyone now
    assert await latest(control, tool_id) == "1.0.0"
    again = await control.client.post(path, headers=staff(control))
    assert again.status_code == 200 and again.json() == body
    assert len(control.state.workflows.signalled) == before + 2  # nothing changed, nothing asked
    events = await logged(control, f"{tool_id}@1.0.0", "tool.version_published")
    assert [(e.org_id, e.actor_id, e.details) for e in events] == [
        (
            None,
            events[0].actor_id,
            {
                "tool_id": tool_id,
                "version": "1.0.0",
                "digest": body["image_digest"],
                "suite_version": SUITE_VERSION,
            },
        )
    ]
    assert events[0].actor_type == "staff"

    await publish(control, tool_id, "1.1.0-rc.1")
    assert await latest(control, tool_id) == "1.0.0"  # a pre-release never names the tool's release
    await publish(control, tool_id, "1.1.0")
    assert await latest(control, tool_id) == "1.1.0"


async def test_only_an_imported_version_that_passed_is_published(
    control: Any, registry: ot.FakeRegistry
) -> None:
    tool_id = new_id()
    for version in ("1.0.0", "1.1.0"):
        await imported(control, registry, manifest(tool_id, version))
    cases = passed_cases()
    failing = [*cases[:-1], {**cases[-1], "passed": False, "outcome": "failed", "errors": ["exit 1"]}]
    assert await keep_report(control.state.db, tool_id, "1.0.0", failing) is True  # type: ignore[arg-type]
    rejected = await control.client.post(f"{URL}/{tool_id}/versions/1.0.0/publish", headers=staff(control))
    assert rejected.status_code == 409 and rejected.json()["type"].endswith("/version-rejected")

    await keep_report(control.state.db, tool_id, "1.1.0", cases)  # type: ignore[arg-type]
    support = await control.client.post(  # reads the registry, never changes it
        f"{URL}/{tool_id}/versions/1.1.0/publish", headers=staff(control, "staff_support")
    )
    assert support.status_code == 403
    await control.client.post(f"{URL}/{tool_id}/versions/1.1.0/retire", headers=staff(control))
    retired = await control.client.post(f"{URL}/{tool_id}/versions/1.1.0/publish", headers=staff(control))
    assert retired.status_code == 409 and retired.json()["type"].endswith("/version-retired")
    missing = await control.client.post(f"{URL}/{tool_id}/versions/9.9.9/publish", headers=staff(control))
    assert missing.status_code == 404
    assert await latest(control, tool_id) is None


async def test_staff_start_a_contract_test_again(
    control: Any, registry: ot.FakeRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool_id = new_id()
    await imported(control, registry, manifest(tool_id))
    path = f"{URL}/{tool_id}/versions/1.0.0/contract-test"
    before = len(control.state.workflows.started)
    first = await control.client.post(path, headers=staff(control))
    second = await control.client.post(path, headers=staff(control))
    assert (first.status_code, second.status_code) == (202, 202), first.text
    ids = [first.json()["workflow_id"], second.json()["workflow_id"]]
    assert ids[0] != ids[1] and all(i.startswith(contract_test_id(tool_id, "1.0.0") + ":") for i in ids)
    assert control.state.workflows.started[before:] == [
        (CONTRACT_TEST_WORKFLOW, ContractTestInput(tool_id, "1.0.0"), i, TOOLS_TASK_QUEUE) for i in ids
    ]
    events = await logged(control, f"{tool_id}@1.0.0", "tool.contract_test_requested")
    assert [e.details for e in events] == [{"tool_id": tool_id, "version": "1.0.0", "status": "imported"}] * 2
    assert (await control.client.post(path, headers=staff(control, "staff_support"))).status_code == 403

    async def down(*args: Any, **kwargs: Any) -> str:
        raise RuntimeError("temporal is down")

    with monkeypatch.context() as mp:
        mp.setattr(control.state.workflows, "start", down)
        unavailable = await control.client.post(path, headers=staff(control))
    assert unavailable.status_code == 503 and unavailable.json()["type"].endswith("/workflows-unavailable")
    assert len(await logged(control, f"{tool_id}@1.0.0", "tool.contract_test_requested")) == 2  # not started

    async with control.state.db.platform_tx() as s:
        await s.execute(update(ToolVersion).where(ToolVersion.tool_id == tool_id).values(status="rejected"))
    never = await control.client.post(path, headers=staff(control))
    assert never.status_code == 409 and never.json()["type"].endswith("/version-rejected")
    unknown = await control.client.post(
        f"{URL}/{tool_id}/versions/9.9.9/contract-test", headers=staff(control)
    )
    assert unknown.status_code == 404


async def test_retiring_a_version(control: Any, registry: ot.FakeRegistry) -> None:
    tool_id = new_id()
    for version in ("1.0.0", "1.1.0", "1.2.0-rc.1"):
        assert (await imported(control, registry, manifest(tool_id, version))).status_code == 201
    await publish(control, tool_id, "1.0.0", "1.1.0")
    before = len(control.state.workflows.signalled)

    r = await control.client.post(f"{URL}/{tool_id}/versions/1.1.0/retire", headers=staff(control))
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "retired" and r.json()["retired_at"] is not None
    detail = (await control.client.get(f"{URL}/{tool_id}", headers=staff(control))).json()
    assert detail["latest_version"] == "1.0.0"  # the newest published release left
    assert [(v["version"], v["status"]) for v in detail["versions"]] == [
        ("1.2.0-rc.1", "imported"),
        ("1.1.0", "retired"),
        ("1.0.0", "published"),
    ]
    assert [w for w, *_ in control.state.workflows.signalled[before:]] == ASKED  # ADR-0092 §6, ADR-0103

    again = await control.client.post(f"{URL}/{tool_id}/versions/1.1.0/retire", headers=staff(control))
    assert again.status_code == 200 and again.json() == r.json()
    assert len(control.state.workflows.signalled) == before + 2  # nothing changed, nothing asked
    events = await audits(control, f"{tool_id}@1.1.0")
    assert [(e.action, e.org_id, e.details) for e in events] == [
        ("tool.version_retired", None, {"tool_id": tool_id, "version": "1.1.0", "was": "published"})
    ]

    await control.client.post(f"{URL}/{tool_id}/versions/1.0.0/retire", headers=staff(control))
    gone = (await control.client.get(f"{URL}/{tool_id}", headers=staff(control))).json()
    assert gone["latest_version"] is None and gone["status"] == "active"


async def test_a_rejected_version_stays_rejected(control: Any, registry: ot.FakeRegistry) -> None:
    tool_id = new_id()
    await imported(control, registry, manifest(tool_id))
    async with control.state.db.platform_tx() as s:
        await s.execute(update(ToolVersion).where(ToolVersion.tool_id == tool_id).values(status="rejected"))
    r = await control.client.post(f"{URL}/{tool_id}/versions/1.0.0/retire", headers=staff(control))
    assert r.status_code == 409 and r.json()["type"].endswith("/version-rejected")
    missing = await control.client.post(f"{URL}/{tool_id}/versions/9.9.9/retire", headers=staff(control))
    assert missing.status_code == 404
    assert (await control.client.post(f"{URL}/{new_id()}/retire", headers=staff(control))).status_code == 404


async def test_retiring_a_tool(control: Any, registry: ot.FakeRegistry) -> None:
    tool_id = new_id()
    for version in ("1.0.0", "1.1.0", "2.0.0"):
        await imported(control, registry, manifest(tool_id, version))
    await publish(control, tool_id, "1.1.0")
    async with control.state.db.platform_tx() as s:
        await s.execute(
            update(ToolVersion)
            .where(ToolVersion.tool_id == tool_id, ToolVersion.version == "2.0.0")
            .values(status="rejected")
        )
    before = len(control.state.workflows.signalled)

    r = await control.client.post(f"{URL}/{tool_id}/retire", headers=staff(control))
    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["status"], body["latest_version"]) == ("retired", None)
    assert [(v["version"], v["status"]) for v in body["versions"]] == [
        ("2.0.0", "rejected"),
        ("1.1.0", "retired"),
        ("1.0.0", "retired"),
    ]
    assert [w for w, *_ in control.state.workflows.signalled[before:]] == ASKED
    again = await control.client.post(f"{URL}/{tool_id}/retire", headers=staff(control))
    assert again.status_code == 200 and again.json()["versions"] == body["versions"]
    assert len(control.state.workflows.signalled) == before + 2
    events = await audits(control, tool_id)
    assert [(e.action, e.target_type, e.details) for e in events] == [
        ("tool.retired", "tool", {"tool_id": tool_id, "versions_retired": 2})
    ]

    newer = await imported(control, registry, manifest(tool_id, "3.0.0"))
    assert newer.status_code == 409 and newer.json()["type"].endswith("/tool-retired")
    known = await control.client.post(
        URL,
        json={"repository": f"tools/{tool_id}", "digest": body["versions"][1]["image_digest"]},
        headers=staff(control),
    )
    assert known.status_code == 200 and known.json()["status"] == "retired"  # a known digest answers its row


async def test_who_may_retire(control: Any, registry: ot.FakeRegistry) -> None:
    tool_id = new_id()
    await imported(control, registry, manifest(tool_id))
    for path in (f"{URL}/{tool_id}/versions/1.0.0/retire", f"{URL}/{tool_id}/retire"):
        assert (await control.client.post(path, headers=staff(control, "staff_support"))).status_code == 403
        token, _ = await control.user(mfa=True)
        assert (await control.client.post(path, headers=control.auth(token))).status_code == 403
        assert (await control.client.post(path)).status_code == 401
    one = await control.client.get(f"{URL}/{tool_id}/versions/1.0.0", headers=staff(control))
    assert one.json()["status"] == "imported"


def test_semver_key_orders_pre_releases_first() -> None:
    versions = ["1.0.0", "1.0.0-rc.1", "0.9.9", "1.0.1", "10.0.0", "2.0.0-alpha"]
    assert sorted(versions, key=semver_key) == [
        "0.9.9",
        "1.0.0-rc.1",
        "1.0.0",
        "1.0.1",
        "2.0.0-alpha",
        "10.0.0",
    ]
    with pytest.raises(ValueError):
        semver_key("1.0")


# ------------------------------------------------------------------------------------- a real registry
@pytest.fixture(scope="module")
def real_registry() -> Iterator[str]:
    from testcontainers.core.container import DockerContainer
    from testcontainers.core.waiting_utils import wait_for_logs

    container = DockerContainer(REGISTRY_IMAGE).with_exposed_ports(5000)
    with container:
        wait_for_logs(container, "listening on", timeout=60)
        yield f"http://{container.get_container_host_ip()}:{container.get_exposed_port(5000)}"


async def test_import_from_a_real_registry(
    control: Any, real_registry: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A multi-platform tool pushed over the Distribution API is imported by its index digest; the image read is
    this machine's, and its manifest is the one in the layers."""
    tool_id = new_id()
    repository = f"tools/{tool_id}"
    amd = ot.tool_image(manifest(tool_id), arch="amd64")
    arm = ot.tool_image(manifest(tool_id), arch="arm64")
    idx = ot.index([(amd, "linux", "amd64"), (arm, "linux", "arm64")])
    async with httpx.AsyncClient(base_url=real_registry) as client:
        digest = await ot.push_index(client, repository, idx, [amd, arm], tag="1.0.0")
        assert await ot.push(client, repository, amd) == amd.digest  # blobs already there are not sent again
        await cs.push_signature(client, repository, digest, cs.TEST_KEY)  # what scripts/push_tools.sh does

    monkeypatch.setattr(
        control.state,
        "settings",
        control.state.settings.model_copy(update={"tool_registry_url": real_registry}),
    )
    monkeypatch.setattr(control.state, "tool_registry_transport", None)
    r = await control.client.post(
        URL, json={"repository": repository, "digest": digest}, headers=staff(control)
    )
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["image_digest"] == digest and body["image"]["image_digest"] in (amd.digest, arm.digest)
    assert body["image"]["signed_by"] == SIGNED_BY
    assert body["manifest"]["id"] == tool_id
    tag = await control.client.post(
        URL, json={"repository": repository, "digest": "1.0.0"}, headers=staff(control)
    )
    assert tag.status_code == 422  # by digest only, even when the tag exists

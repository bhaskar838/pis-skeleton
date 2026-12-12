"""M-09's tool registry API (P3-T2a, ADR-0085) on a real Control DB: import by digest, immutable versions, the
manifest checked against the contract and the CBM, registry failures, who may do what, the platform audit chain. Most
tests serve images from memory; the last ones push to a real Distribution registry (``registry:2``) and import from it.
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
from sqlalchemy import select

from control_api import oci_testing as ot
from control_api.models import AuditEvent, Tool
from control_api.tool_registry import semver_key

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[3]
EXAMPLE = json.loads((ROOT / "contracts" / "examples" / "tool_manifest.v1.json").read_text(encoding="utf-8"))
REGISTRY_IMAGE = os.environ.get("DCS_TEST_REGISTRY_IMAGE", "registry:2")
URL = "/v1/admin/registry/tools"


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
    assert len([p for p in registry.requests if "/manifests/" in p]) == 1  # a known digest is not read again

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
    }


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
    assert (
        missing.status_code == 422
        and missing.json()["detail"] == "The image cannot be a tool: not in the registry."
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
    assert body["manifest"]["id"] == tool_id
    tag = await control.client.post(
        URL, json={"repository": repository, "digest": "1.0.0"}, headers=staff(control)
    )
    assert tag.status_code == 422  # by digest only, even when the tag exists

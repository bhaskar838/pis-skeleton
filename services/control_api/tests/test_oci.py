"""Reading a tool image from the registry without running it (P3-T2a, ADR-0085): the manifest file found in the
layers from the top, whiteouts, image indexes, Docker's media types, digests checked, sizes capped, registry failures
told apart from images that cannot be tools. An in-memory registry; ``test_tool_registry.py`` uses a real one."""

from __future__ import annotations

import json
import platform
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest

from control_api import oci
from control_api import oci_testing as ot

REPO = "tools/ref.echo"
MANIFEST = {"id": "ref.echo", "version": "0.1.0", "note": "the reader does not check the contract"}


@pytest.fixture
def registry() -> ot.FakeRegistry:
    return ot.FakeRegistry()


@pytest.fixture
async def client(registry: ot.FakeRegistry) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(base_url="http://registry.test", transport=registry.transport()) as c:
        yield c


async def refused(
    client: httpx.AsyncClient, digest: str, repository: str = REPO, **kw: Any
) -> oci.ImageError:
    with pytest.raises(oci.ImageError) as caught:
        await oci.read_image(client, repository, digest, **kw)
    return caught.value


async def test_reads_the_manifest_and_the_image_facts(
    registry: ot.FakeRegistry, client: httpx.AsyncClient
) -> None:
    img = ot.tool_image(
        MANIFEST, env=["PATH=/usr/bin", "DCS_TOOL_MODULE=ref_tools.echo", "API_KEY=s3cret"], labels={"a": "b"}
    )
    digest = registry.add(REPO, img)
    found = await oci.read_image(client, REPO, digest)
    assert found.tool_manifest == MANIFEST
    assert (found.repository, found.digest, found.image_digest) == (REPO, digest, digest)
    assert found.platform == "linux/amd64" and found.user == "10001:10001"
    assert found.entrypoint == ["python", "-m", "dcs_tool_sdk"] and found.cmd == []
    assert found.layers == 2 and found.size == sum(len(b.data) for b in img.blobs[1:])
    assert found.labels == {"a": "b"}
    facts = found.facts()
    assert facts["env_names"] == ["API_KEY", "DCS_TOOL_MODULE", "PATH"]  # names only
    assert "s3cret" not in json.dumps(facts)
    assert registry.requests[0] == f"/v2/{REPO}/manifests/{digest}"


async def test_the_topmost_layer_with_the_file_wins(
    registry: ot.FakeRegistry, client: httpx.AsyncClient
) -> None:
    lower = ot.layer({"dcs/manifest.json": json.dumps({"id": "old"}).encode()})
    upper = ot.layer({"dcs/manifest.json": json.dumps({"id": "new"}).encode()}, media_type=ot.OCI_TAR)
    unrelated = ot.layer({"opt/tool/x.py": b"pass"})
    digest = registry.add(REPO, ot.image([lower, upper, unrelated]))
    assert (await oci.read_image(client, REPO, digest)).tool_manifest == {"id": "new"}
    # the layer above the file was read, then the file's; the lowest never
    blobs = [p for p in registry.requests if "/blobs/" in p]
    assert len(blobs) == 3  # config, unrelated, upper
    assert not any(p.endswith(lower.digest) for p in blobs)


@pytest.mark.parametrize("whiteout", ["dcs/.wh.manifest.json", "dcs/.wh..wh..opq", ".wh.dcs"])
async def test_a_whiteout_above_the_file_removes_it(
    registry: ot.FakeRegistry, client: httpx.AsyncClient, whiteout: str
) -> None:
    lower = ot.layer({"dcs/manifest.json": b"{}"})
    digest = registry.add(REPO, ot.image([lower, ot.layer({whiteout: b""})]))
    assert (await refused(client, digest)).reason == "the image has no /dcs/manifest.json"


async def test_an_opaque_directory_keeps_its_own_layers_file(
    registry: ot.FakeRegistry, client: httpx.AsyncClient
) -> None:
    lower = ot.layer({"dcs/manifest.json": b'{"id": "old"}'})
    upper = ot.layer({"dcs/.wh..wh..opq": b"", "dcs/manifest.json": b'{"id": "new"}'})
    digest = registry.add(REPO, ot.image([lower, upper]))
    assert (await oci.read_image(client, REPO, digest)).tool_manifest == {"id": "new"}


async def test_an_image_without_the_file_is_refused(
    registry: ot.FakeRegistry, client: httpx.AsyncClient
) -> None:
    digest = registry.add(REPO, ot.image([ot.layer({"./etc/passwd": b"root"})]))
    err = await refused(client, digest)
    assert err.reason == "the image has no /dcs/manifest.json" and not err.upstream


async def test_an_index_gives_this_machines_image_or_the_first_linux_one(
    registry: ot.FakeRegistry, client: httpx.AsyncClient
) -> None:
    amd = ot.tool_image({"id": "amd"}, arch="amd64")
    arm = ot.tool_image({"id": "arm"}, arch="arm64")
    idx = ot.index([(amd, "linux", "amd64"), (arm, "linux", "arm64")])
    digest = registry.add_index(REPO, idx, [amd, arm])
    found = await oci.read_image(client, REPO, digest, arch="arm64")
    assert (found.digest, found.image_digest, found.tool_manifest) == (digest, arm.digest, {"id": "arm"})
    assert found.platform == "linux/arm64"
    assert (await oci.read_image(client, REPO, digest, arch="s390x")).tool_manifest == {"id": "amd"}
    assert (await oci.read_image(client, REPO, digest)).image_digest in (amd.digest, arm.digest)


async def test_an_index_without_a_linux_image_is_refused(
    registry: ot.FakeRegistry, client: httpx.AsyncClient
) -> None:
    win = ot.tool_image({"id": "win"})
    digest = registry.add_index(REPO, ot.index([(win, "windows", "amd64")]), [win])
    assert (await refused(client, digest)).reason == "the index has no Linux image"


def test_pick_image_skips_entries_that_are_not_images() -> None:
    good = "sha256:" + "a" * 64
    doc = {
        "manifests": [
            "junk",
            {
                "mediaType": "application/vnd.oci.image.index.v1+json",
                "digest": good,
                "platform": {"os": "linux"},
            },
            {"mediaType": oci.OCI_MANIFEST, "digest": "sha256:short", "platform": {"os": "linux"}},
            {
                "mediaType": oci.OCI_MANIFEST,
                "digest": good,
                "platform": {"os": "linux", "architecture": "arm64"},
            },
        ]
    }
    assert oci.pick_image(doc, "amd64") == good


async def test_docker_media_types_are_read(registry: ot.FakeRegistry, client: httpx.AsyncClient) -> None:
    top = ot.layer({"dcs/manifest.json": b'{"id": "docker"}'}, media_type=ot.DOCKER_GZIP)
    img = ot.image([top], docker=True)
    digest = registry.add_index(REPO, ot.index([(img, "linux", "amd64")], docker=True), [img])
    assert (await oci.read_image(client, REPO, digest, arch="amd64")).tool_manifest == {"id": "docker"}


@pytest.mark.parametrize(
    ("repository", "digest", "reason"),
    [
        ("tools/ref.echo", "latest", "digest: sha256:<64 hex digits>; a tag is not accepted"),
        ("tools/ref.echo", "sha256:" + "A" * 64, "digest: sha256:<64 hex digits>; a tag is not accepted"),
        ("Tools/Echo", "sha256:" + "a" * 64, "repository: lower-case path components only"),
        ("../etc", "sha256:" + "a" * 64, "repository: lower-case path components only"),
        ("a/" * 6 + "b", "sha256:" + "a" * 64, "repository: lower-case path components only"),
    ],
)
async def test_references_are_checked_before_the_registry_is_asked(
    registry: ot.FakeRegistry, client: httpx.AsyncClient, repository: str, digest: str, reason: str
) -> None:
    assert (await refused(client, digest, repository)).reason == reason
    assert registry.requests == []


@pytest.mark.parametrize(
    ("status", "reason", "upstream"),
    [
        (404, "not in the registry", False),
        (401, "the registry refused access", True),
        (403, "the registry refused access", True),
        (500, "the registry answered 500", True),
    ],
)
async def test_registry_answers_are_told_apart(
    registry: ot.FakeRegistry, client: httpx.AsyncClient, status: int, reason: str, upstream: bool
) -> None:
    registry.fail = status
    err = await refused(client, "sha256:" + "a" * 64)
    assert (err.reason, err.upstream) == (reason, upstream)
    assert "registry says no" not in str(err)  # never what the registry sent


async def test_an_unreachable_registry_is_upstream() -> None:
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    async with httpx.AsyncClient(base_url="http://registry.test", transport=httpx.MockTransport(down)) as c:
        err = await refused(c, "sha256:" + "a" * 64)
    assert (err.reason, err.upstream) == ("the registry is unreachable", True)


async def test_a_blob_failure_is_reported_by_kind(
    registry: ot.FakeRegistry, client: httpx.AsyncClient
) -> None:
    img = ot.tool_image(MANIFEST)
    digest = registry.add(REPO, img)
    top = img.blobs[-1]
    del registry.blobs[(REPO, top.digest)]
    assert (await refused(client, digest)).reason == "a blob of the image is not in the registry"

    def flaky(request: httpx.Request) -> httpx.Response:
        if "/blobs/" in request.url.path:
            return httpx.Response(503)
        return registry.handle(request)

    async with httpx.AsyncClient(base_url="http://r.test", transport=httpx.MockTransport(flaky)) as c:
        err = await refused(c, digest)
    assert (err.reason, err.upstream) == ("the registry answered 503", True)

    def broken(request: httpx.Request) -> httpx.Response:
        if "/blobs/" in request.url.path:
            raise httpx.ReadError("reset", request=request)
        return registry.handle(request)

    async with httpx.AsyncClient(base_url="http://r.test", transport=httpx.MockTransport(broken)) as c:
        err = await refused(c, digest)
    assert (err.reason, err.upstream) == ("the registry is unreachable", True)


async def test_content_is_checked_against_its_digest(
    registry: ot.FakeRegistry, client: httpx.AsyncClient
) -> None:
    img = ot.tool_image(MANIFEST)
    digest = registry.add(REPO, img)
    registry.tamper[digest] = img.manifest.data + b" "
    assert (await refused(client, digest)).reason == "content does not match its digest"
    registry.tamper = {img.blobs[-1].digest: ot.layer({"dcs/manifest.json": b'{"id": "evil"}'}).data}
    assert (await refused(client, digest)).reason == "a blob does not match its digest"


@pytest.mark.parametrize(
    ("top", "reason"),
    [
        (ot.layer(links={"dcs/manifest.json": "/etc/passwd"}), "/dcs/manifest.json is not a regular file"),
        (
            ot.layer({"dcs/manifest.json": b" " * (256 * 1024 + 1)}),
            "/dcs/manifest.json is larger than 256 KiB",
        ),
        (ot.layer({"dcs/manifest.json": b"{not json"}), "/dcs/manifest.json is not JSON"),
        (ot.Blob(ot.OCI_GZIP, b"not gzip at all"), "a layer is not a readable tar archive"),
        (ot.Blob(ot.OCI_TAR, b"\x00" * 10), "a layer is not a readable tar archive"),
        (
            ot.Blob("application/vnd.oci.image.layer.v1.tar+zstd", b""),
            "a layer is neither tar nor gzip-compressed tar",
        ),
    ],
)
async def test_the_file_must_be_a_small_regular_json_file_in_a_tar(
    registry: ot.FakeRegistry, client: httpx.AsyncClient, top: ot.Blob, reason: str
) -> None:
    digest = registry.add(REPO, ot.image([ot.layer({"etc/hostname": b"x"}), top]))
    assert (await refused(client, digest)).reason == reason


async def test_the_image_manifest_must_be_one(registry: ot.FakeRegistry, client: httpx.AsyncClient) -> None:
    def served(doc: Any, media_type: str = oci.OCI_MANIFEST) -> str:
        blob = ot.Blob(media_type, doc if isinstance(doc, bytes) else json.dumps(doc).encode())
        registry.manifests[(REPO, blob.digest)] = blob
        return blob.digest

    config = ot.Blob(ot.OCI_CONFIG, b"{}")
    registry.blobs[(REPO, config.digest)] = config.data
    layer = ot.layer({"dcs/manifest.json": b"{}"})
    cases = {
        served(b"[1, 2"): "manifest: not JSON",
        served([1, 2]): "manifest: not a JSON object",
        served({"mediaType": "application/vnd.cncf.helm.config.v1+json"}): "not an image manifest",
        served({"mediaType": oci.OCI_MANIFEST, "config": config.descriptor(), "layers": []}): (
            "the image manifest has no config or no layers"
        ),
        served(
            {"mediaType": oci.OCI_MANIFEST, "config": {"digest": "md5:1"}, "layers": [layer.descriptor()]}
        ): ("the image config has no sha256 digest"),
        served({"mediaType": oci.OCI_MANIFEST, "config": config.descriptor(), "layers": ["x"]}): (
            "a layer entry is not an object"
        ),
        served({"mediaType": oci.OCI_MANIFEST, "config": config.descriptor(), "layers": [{"digest": "x"}]}): (
            "a layer has no sha256 digest"
        ),
    }
    for digest, reason in cases.items():
        assert (await refused(client, digest)).reason == reason


async def test_the_media_type_header_counts_when_the_body_has_none(
    registry: ot.FakeRegistry, client: httpx.AsyncClient
) -> None:
    img = ot.tool_image({"id": "headed"})
    doc = json.loads(img.manifest.data)
    del doc["mediaType"]
    bare = ot.Blob(oci.OCI_MANIFEST, json.dumps(doc).encode())
    registry.add(REPO, img)
    registry.manifests[(REPO, bare.digest)] = bare
    assert (await oci.read_image(client, REPO, bare.digest)).tool_manifest == {"id": "headed"}


async def test_sizes_are_capped(
    registry: ot.FakeRegistry, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    img = ot.tool_image(
        MANIFEST, config=b'{"os": "linux", "architecture": "amd64", "pad": "' + b"x" * 4000 + b'"}'
    )
    digest = registry.add(REPO, img)
    monkeypatch.setattr(oci, "MAX_CONFIG_BYTES", 1024)
    assert (await refused(client, digest)).reason == "a blob is larger than allowed"
    monkeypatch.setattr(oci, "MAX_INDEX_BYTES", 64)
    assert (await refused(client, digest)).reason == "larger than allowed"


async def test_a_config_that_is_not_json_is_refused(
    registry: ot.FakeRegistry, client: httpx.AsyncClient
) -> None:
    digest = registry.add(REPO, ot.tool_image(MANIFEST, config=b"\x00\x01"))
    assert (await refused(client, digest)).reason == "image config: not JSON"


def test_machine_arch_names_the_docker_architecture(monkeypatch: pytest.MonkeyPatch) -> None:
    for machine, arch in (
        ("x86_64", "amd64"),
        ("AMD64", "amd64"),
        ("aarch64", "arm64"),
        ("riscv64", "amd64"),
    ):
        monkeypatch.setattr(platform, "machine", lambda m=machine: m)
        assert oci.machine_arch() == arch

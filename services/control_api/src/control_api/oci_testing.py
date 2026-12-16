"""Test toolkit for the tool registry (ADR-0085): OCI images built in memory, a registry that serves them to an
``httpx`` client, and a push to a real registry over the Distribution API. Never imported by production code.

``tool_image(manifest)`` is the usual start: a base layer, then a layer with ``/dcs/manifest.json`` and the tool's
code, as ``infra/docker/tool.Dockerfile`` and a tool's own Dockerfile make them.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import tarfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import httpx

from control_api.oci import DOCKER_LIST, DOCKER_MANIFEST, OCI_INDEX, OCI_MANIFEST

OCI_CONFIG = "application/vnd.oci.image.config.v1+json"
DOCKER_CONFIG = "application/vnd.docker.container.image.v1+json"
OCI_GZIP = "application/vnd.oci.image.layer.v1.tar+gzip"
OCI_TAR = "application/vnd.oci.image.layer.v1.tar"
DOCKER_GZIP = "application/vnd.docker.image.rootfs.diff.tar.gzip"


def digest_of(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


@dataclass(frozen=True)
class Blob:
    media_type: str
    data: bytes

    @property
    def digest(self) -> str:
        return digest_of(self.data)

    def descriptor(self, **extra: Any) -> dict[str, Any]:
        return {"mediaType": self.media_type, "digest": self.digest, "size": len(self.data), **extra}


def layer(
    files: Mapping[str, bytes] | None = None,
    *,
    links: Mapping[str, str] | None = None,
    dirs: Sequence[str] = (),
    media_type: str = OCI_GZIP,
) -> Blob:
    """A layer holding ``files`` (path: content), symbolic ``links`` (path: target) and empty ``dirs``; a path whose
    name starts with ``.wh.`` is a whiteout, as Docker writes them."""
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for name in dirs:
            info = tarfile.TarInfo(name)
            info.type, info.mode = tarfile.DIRTYPE, 0o755
            tar.addfile(info)
        for name, data in (files or {}).items():
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(data), 0o644
            tar.addfile(info, io.BytesIO(data))
        for name, target in (links or {}).items():
            info = tarfile.TarInfo(name)
            info.type, info.linkname = tarfile.SYMTYPE, target
            tar.addfile(info)
    data = raw.getvalue()
    if media_type != OCI_TAR:
        data = gzip.compress(data, mtime=0)
    return Blob(media_type, data)


@dataclass(frozen=True)
class Image:
    """One platform's image: its manifest and every blob it names."""

    manifest: Blob
    blobs: tuple[Blob, ...]

    @property
    def digest(self) -> str:
        return self.manifest.digest


def image(
    layers: Sequence[Blob],
    *,
    arch: str = "amd64",
    user: str = "10001:10001",
    entrypoint: Sequence[str] = ("python", "-m", "dcs_tool_sdk"),
    env: Sequence[str] = ("PATH=/usr/local/bin:/usr/bin:/bin", "DCS_TOOL_MODULE=ref_tools.echo"),
    labels: Mapping[str, str] | None = None,
    docker: bool = False,
    config: bytes | None = None,
) -> Image:
    """An image of ``layers`` (bottom first) for ``linux/<arch>``; ``docker`` writes Docker's media types."""
    if config is None:
        config = json.dumps(
            {
                "architecture": arch,
                "os": "linux",
                "config": {
                    "User": user,
                    "Entrypoint": list(entrypoint),
                    "Env": list(env),
                    "Labels": dict(labels or {}),
                },
                "rootfs": {"type": "layers", "diff_ids": [digest_of(b"") for _ in layers]},
            },
            sort_keys=True,
        ).encode()
    config_blob = Blob(DOCKER_CONFIG if docker else OCI_CONFIG, config)
    kind = DOCKER_MANIFEST if docker else OCI_MANIFEST
    manifest = {
        "schemaVersion": 2,
        "mediaType": kind,
        "config": config_blob.descriptor(),
        "layers": [b.descriptor() for b in layers],
    }
    body = json.dumps(manifest, sort_keys=True).encode()
    return Image(Blob(kind, body), (config_blob, *layers))


def tool_image(manifest: Any, *, arch: str = "amd64", raw: bytes | None = None, **kwargs: Any) -> Image:
    """A tool's image: a base layer, then ``/dcs/manifest.json`` (``manifest`` as JSON, or ``raw`` bytes) and code."""
    base = layer(
        {"etc/os-release": b"ID=debian\n", "usr/local/bin/python3": b"\x7fELF"}, dirs=["dcs", "dcs/in"]
    )
    text = raw if raw is not None else json.dumps(manifest, indent=2).encode()
    top = layer({"dcs/manifest.json": text, "opt/tool/ref_tools/__init__.py": b""})
    return image([base, top], arch=arch, **kwargs)


def index(images: Sequence[tuple[Image, str, str]], *, docker: bool = False) -> Blob:
    """An index (a manifest list) of ``(image, os, architecture)``."""
    kind = DOCKER_LIST if docker else OCI_INDEX
    doc = {
        "schemaVersion": 2,
        "mediaType": kind,
        "manifests": [
            i.manifest.descriptor(platform={"os": os, "architecture": arch}) for i, os, arch in images
        ],
    }
    return Blob(kind, json.dumps(doc, sort_keys=True).encode())


@dataclass
class FakeRegistry:
    """Serves images to an ``httpx`` client as a Distribution registry does, from memory. ``fail`` answers every
    request with that status; ``tamper`` serves other bytes under a digest; ``requests`` records each path.
    ``tags`` name manifests as a push with a tag does (cosign's signatures, ``sha256-<hex>.sig``). What ``add``
    and ``add_index`` add is signed with ``cosign_testing.TEST_KEY``, which test environments trust, unless
    ``unsigned``."""

    manifests: dict[tuple[str, str], Blob] = field(default_factory=dict)
    tags: dict[tuple[str, str], str] = field(default_factory=dict)
    blobs: dict[tuple[str, str], bytes] = field(default_factory=dict)
    requests: list[str] = field(default_factory=list)
    fail: int | None = None
    tamper: dict[str, bytes] = field(default_factory=dict)
    unsigned: bool = False

    def add(self, repository: str, img: Image, *, signed: bool = True) -> str:
        self._put(repository, img)
        if signed:
            self._sign(repository, img.digest)
        return img.digest

    def _put(self, repository: str, img: Image) -> None:
        self.manifests[(repository, img.digest)] = img.manifest
        for b in img.blobs:
            self.blobs[(repository, b.digest)] = b.data

    def _sign(self, repository: str, digest: str) -> None:
        if not self.unsigned:
            from control_api.cosign_testing import sign  # it builds on this module

            sign(self, repository, digest)

    def tag(self, repository: str, tag: str, img: Image) -> str:
        self._put(repository, img)
        self.tags[(repository, tag)] = img.digest
        return img.digest

    def add_index(self, repository: str, idx: Blob, images: Sequence[Image]) -> str:
        for img in images:
            self.add(repository, img, signed=False)
        self.manifests[(repository, idx.digest)] = idx
        self._sign(repository, idx.digest)  # what is imported: the index
        return idx.digest

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.requests.append(path)
        if self.fail is not None:
            return httpx.Response(self.fail, text="registry says no")
        if not path.startswith("/v2/"):
            return httpx.Response(404)
        rest = path[len("/v2/") :]
        for kind in ("manifests", "blobs"):
            repository, sep, digest = rest.rpartition(f"/{kind}/")
            if not sep:
                continue
            if kind == "manifests":
                digest = self.tags.get((repository, digest), digest)
            if kind == "manifests" and (repository, digest) in self.manifests:
                blob = self.manifests[(repository, digest)]
                return httpx.Response(
                    200, content=self.tamper.get(digest, blob.data), headers={"Content-Type": blob.media_type}
                )
            if kind == "blobs" and (repository, digest) in self.blobs:
                return httpx.Response(200, content=self.tamper.get(digest, self.blobs[(repository, digest)]))
        return httpx.Response(404, json={"errors": [{"code": "MANIFEST_UNKNOWN"}]})

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)


async def push(client: httpx.AsyncClient, repository: str, img: Image, *, tag: str | None = None) -> str:
    """Pushes ``img`` to a real registry over the Distribution API (monolithic blob uploads); returns its digest."""
    for b in img.blobs:
        await _push_blob(client, repository, b)
    return await _put_manifest(client, repository, img.manifest, tag)


async def push_index(
    client: httpx.AsyncClient, repository: str, idx: Blob, images: Sequence[Image], *, tag: str | None = None
) -> str:
    for img in images:
        await push(client, repository, img)
    return await _put_manifest(client, repository, idx, tag)


async def _push_blob(client: httpx.AsyncClient, repository: str, b: Blob) -> None:
    head = await client.head(f"/v2/{repository}/blobs/{b.digest}")
    if head.status_code == 200:
        return
    started = await client.post(f"/v2/{repository}/blobs/uploads/")
    started.raise_for_status()
    location = started.headers["Location"]
    url = httpx.URL(location) if location.startswith("http") else client.base_url.join(location)
    url = url.copy_merge_params({"digest": b.digest})
    done = await client.put(url, content=b.data, headers={"Content-Type": "application/octet-stream"})
    done.raise_for_status()


async def _put_manifest(client: httpx.AsyncClient, repository: str, m: Blob, tag: str | None) -> str:
    r = await client.put(
        f"/v2/{repository}/manifests/{tag or m.digest}",
        content=m.data,
        headers={"Content-Type": m.media_type},
    )
    r.raise_for_status()
    return m.digest

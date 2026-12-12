"""Reading a tool image from the OCI registry without running it (Phase 3 plan D2, ADR-0085).

``read_image(client, repository, digest)`` follows the OCI Distribution API on the deployment's registry: the
manifest at ``digest`` (from an image index, the Linux image for this machine's architecture, else the first Linux
one: the manifest file is the same in each), its config, then its layers from the top down until one holds
``dcs/manifest.json``, or a whiteout that removed it. Each blob is checked against its digest before anything in it
is read, and sizes are capped. Nothing in the image runs, and no layer is unpacked: the one file is read from the
layer's tar stream.

Only the deployment's registry is ever asked (the client's base URL), and only by digest: a tag can move, a digest
cannot. Errors are ``ImageError`` with a short reason for staff; they never quote what the registry sent.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import platform
import re
import tarfile
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import IO, Any, Final

import httpx

MANIFEST_PATH: Final = "dcs/manifest.json"
MAX_INDEX_BYTES: Final = 256 * 1024
MAX_CONFIG_BYTES: Final = 1024 * 1024
MAX_TOOL_MANIFEST_BYTES: Final = 256 * 1024
MAX_LAYER_BYTES: Final = 1024 * 1024 * 1024  # one compressed layer
MAX_READ_BYTES: Final = 2 * 1024 * 1024 * 1024  # all layers read for one image
SPOOL_BYTES: Final = 16 * 1024 * 1024  # a layer up to this size stays in memory

REPOSITORY = re.compile(
    r"^[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*(?:/[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*){0,4}$"
)
DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")

OCI_INDEX = "application/vnd.oci.image.index.v1+json"
OCI_MANIFEST = "application/vnd.oci.image.manifest.v1+json"
DOCKER_LIST = "application/vnd.docker.distribution.manifest.list.v2+json"
DOCKER_MANIFEST = "application/vnd.docker.distribution.manifest.v2+json"
INDEXES = frozenset({OCI_INDEX, DOCKER_LIST})
MANIFESTS = frozenset({OCI_MANIFEST, DOCKER_MANIFEST})
GZIP_LAYERS = frozenset(
    {"application/vnd.oci.image.layer.v1.tar+gzip", "application/vnd.docker.image.rootfs.diff.tar.gzip"}
)
TAR_LAYERS = frozenset({"application/vnd.oci.image.layer.v1.tar"})
ACCEPT = ", ".join([OCI_INDEX, OCI_MANIFEST, DOCKER_LIST, DOCKER_MANIFEST])
_ARCH = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}


class ImageError(Exception):
    """The image cannot be imported: ``reason`` says why, for staff (no registry text, no file contents).
    ``upstream``: the registry failed or refused, not the image; trying again later may work."""

    def __init__(self, reason: str, *, upstream: bool = False) -> None:
        super().__init__(reason)
        self.reason = reason
        self.upstream = upstream


@dataclass(frozen=True)
class Image:
    """What the registry holds at a digest: the tool's manifest and facts about the image itself."""

    repository: str
    digest: str  # what was imported: an index or an image manifest
    image_digest: str  # the Linux image's own manifest
    tool_manifest: Any
    platform: str
    user: str
    entrypoint: list[str]
    cmd: list[str]
    env_names: list[str]
    layers: int
    size: int
    labels: dict[str, str] = field(default_factory=dict)

    def facts(self) -> dict[str, Any]:
        """What is kept with the version: no environment values, only their names."""
        return {
            "image_digest": self.image_digest,
            "platform": self.platform,
            "user": self.user,
            "entrypoint": self.entrypoint,
            "cmd": self.cmd,
            "env_names": self.env_names,
            "layers": self.layers,
            "size": self.size,
        }


def check_reference(repository: str, digest: str) -> None:
    if not REPOSITORY.fullmatch(repository) or len(repository) > 255:
        raise ImageError("repository: lower-case path components only")
    if not DIGEST.fullmatch(digest):
        raise ImageError("digest: sha256:<64 hex digits>; a tag is not accepted")


def machine_arch() -> str:
    return _ARCH.get(platform.machine().lower(), "amd64")


async def _get(
    client: httpx.AsyncClient, url: str, *, accept: str | None = None, limit: int
) -> tuple[bytes, str]:
    headers = {"Accept": accept} if accept else {}
    try:
        async with client.stream("GET", url, headers=headers) as response:
            if response.status_code == 404:
                raise ImageError("not in the registry")
            if response.status_code in (401, 403):
                raise ImageError("the registry refused access", upstream=True)
            if response.status_code != 200:
                raise ImageError(f"the registry answered {response.status_code}", upstream=True)
            body = bytearray()
            async for chunk in response.aiter_bytes():
                body += chunk
                if len(body) > limit:
                    raise ImageError("larger than allowed")
            return bytes(body), response.headers.get("content-type", "").split(";")[0].strip()
    except httpx.HTTPError:
        raise ImageError("the registry is unreachable", upstream=True) from None


def _verified(body: bytes, digest: str) -> None:
    if "sha256:" + hashlib.sha256(body).hexdigest() != digest:
        raise ImageError("content does not match its digest")


def _json(body: bytes, what: str) -> dict[str, Any]:
    try:
        doc = json.loads(body)
    except ValueError:
        raise ImageError(f"{what}: not JSON") from None
    if not isinstance(doc, dict):
        raise ImageError(f"{what}: not a JSON object")
    return doc


def _media_type(doc: dict[str, Any], header: str) -> str:
    kind = doc.get("mediaType") or header
    return kind if isinstance(kind, str) else ""


def pick_image(index: dict[str, Any], arch: str) -> str:
    """The digest of the index's Linux image for ``arch``, else of its first Linux image."""
    linux: list[tuple[str, str]] = []
    for entry in index.get("manifests", []):
        if not isinstance(entry, dict) or entry.get("mediaType") not in MANIFESTS:
            continue
        where = entry.get("platform") or {}
        if (
            where.get("os") == "linux"
            and isinstance(entry.get("digest"), str)
            and DIGEST.fullmatch(entry["digest"])
        ):
            linux.append((str(where.get("architecture", "")), entry["digest"]))
    for found, digest in linux:
        if found == arch:
            return digest
    if not linux:
        raise ImageError("the index has no Linux image")
    return linux[0][1]


async def _blob(client: httpx.AsyncClient, repository: str, digest: str, sink: IO[bytes], limit: int) -> int:
    """Streams blob ``digest`` (the config or a layer) into ``sink``, checking its digest; returns its size."""
    hasher = hashlib.sha256()
    size = 0
    try:
        async with client.stream("GET", f"/v2/{repository}/blobs/{digest}") as response:
            if response.status_code == 404:
                raise ImageError("a blob of the image is not in the registry")
            if response.status_code != 200:
                raise ImageError(f"the registry answered {response.status_code}", upstream=True)
            async for chunk in response.aiter_bytes():
                size += len(chunk)
                if size > limit:
                    raise ImageError("a blob is larger than allowed")
                hasher.update(chunk)
                sink.write(chunk)
    except httpx.HTTPError:
        raise ImageError("the registry is unreachable", upstream=True) from None
    if "sha256:" + hasher.hexdigest() != digest:
        raise ImageError("a blob does not match its digest")
    return size


def _member_path(name: str) -> str:
    while name.startswith(("./", "/")):
        name = name[2:] if name.startswith("./") else name[1:]
    return name


def find_in_layer(stream: IO[bytes], compressed: bool) -> tuple[str, bytes | None]:
    """In one layer's tar: ``("found", bytes)``, ``("removed", None)`` when a whiteout hides the file, or
    ``("absent", None)``. Only a regular file within 256 KiB counts."""
    fileobj: IO[bytes] | gzip.GzipFile = gzip.GzipFile(fileobj=stream, mode="rb") if compressed else stream
    removed = False
    try:
        with tarfile.open(fileobj=fileobj, mode="r|") as tar:
            for member in tar:
                path = _member_path(member.name)
                if path == MANIFEST_PATH:
                    if not member.isfile():
                        raise ImageError("/dcs/manifest.json is not a regular file")
                    if member.size > MAX_TOOL_MANIFEST_BYTES:
                        raise ImageError("/dcs/manifest.json is larger than 256 KiB")
                    handle = tar.extractfile(member)
                    if handle is None:  # pragma: no cover - a regular file always has one
                        raise ImageError("/dcs/manifest.json cannot be read")
                    return "found", handle.read()
                if path in ("dcs/.wh.manifest.json", "dcs/.wh..wh..opq", ".wh.dcs"):
                    removed = True
    except (tarfile.TarError, OSError, EOFError):
        raise ImageError("a layer is not a readable tar archive") from None
    return ("removed" if removed else "absent"), None


async def read_image(
    client: httpx.AsyncClient, repository: str, digest: str, *, arch: str | None = None
) -> Image:
    """The tool's manifest and image facts at ``repository@digest`` (see the module's docstring)."""
    check_reference(repository, digest)
    body, header = await _get(
        client, f"/v2/{repository}/manifests/{digest}", accept=ACCEPT, limit=MAX_INDEX_BYTES
    )
    _verified(body, digest)
    doc = _json(body, "manifest")
    kind = _media_type(doc, header)
    image_digest = digest
    if kind in INDEXES:
        image_digest = pick_image(doc, arch or machine_arch())
        body, header = await _get(
            client, f"/v2/{repository}/manifests/{image_digest}", accept=ACCEPT, limit=MAX_INDEX_BYTES
        )
        _verified(body, image_digest)
        doc = _json(body, "manifest")
        kind = _media_type(doc, header)
    if kind not in MANIFESTS:
        raise ImageError("not an image manifest")
    config_ref, layers = doc.get("config"), doc.get("layers")
    if not isinstance(config_ref, dict) or not isinstance(layers, list) or not layers:
        raise ImageError("the image manifest has no config or no layers")
    config_digest = config_ref.get("digest")
    if not isinstance(config_digest, str) or not DIGEST.fullmatch(config_digest):
        raise ImageError("the image config has no sha256 digest")
    buffer = io.BytesIO()
    await _blob(client, repository, config_digest, buffer, MAX_CONFIG_BYTES)
    config = _json(buffer.getvalue(), "image config")
    tool_manifest = await _tool_manifest(client, repository, layers)
    run = config.get("config") or {}
    return Image(
        repository=repository,
        digest=digest,
        image_digest=image_digest,
        tool_manifest=tool_manifest,
        platform=f"{config.get('os', '?')}/{config.get('architecture', '?')}",
        user=str(run.get("User") or ""),
        entrypoint=_strings(run.get("Entrypoint")),
        cmd=_strings(run.get("Cmd")),
        env_names=sorted({entry.split("=", 1)[0] for entry in _strings(run.get("Env"))}),
        layers=len(layers),
        size=sum(int(layer.get("size", 0)) for layer in layers if isinstance(layer, dict)),
        labels={str(k): str(v) for k, v in (run.get("Labels") or {}).items()},
    )


def _strings(value: Any) -> list[str]:
    return [str(v) for v in value] if isinstance(value, list) else []


async def _tool_manifest(client: httpx.AsyncClient, repository: str, layers: Sequence[Any]) -> Any:
    """The parsed ``/dcs/manifest.json`` of the topmost layer that has it; a whiteout above it means none."""
    read = 0
    for layer in reversed(layers):
        if not isinstance(layer, dict):
            raise ImageError("a layer entry is not an object")
        media, digest = layer.get("mediaType"), layer.get("digest")
        if not isinstance(digest, str) or not DIGEST.fullmatch(digest):
            raise ImageError("a layer has no sha256 digest")
        if media not in GZIP_LAYERS and media not in TAR_LAYERS:
            raise ImageError("a layer is neither tar nor gzip-compressed tar")
        with tempfile.SpooledTemporaryFile(max_size=SPOOL_BYTES) as spool:
            read += await _blob(
                client, repository, digest, spool, min(MAX_LAYER_BYTES, MAX_READ_BYTES - read)
            )
            spool.seek(0)
            outcome, data = find_in_layer(spool, compressed=media in GZIP_LAYERS)
        if outcome == "found" and data is not None:
            try:
                return json.loads(data)
            except ValueError:
                raise ImageError("/dcs/manifest.json is not JSON") from None
        if outcome == "removed":
            break
    raise ImageError("the image has no /dcs/manifest.json")

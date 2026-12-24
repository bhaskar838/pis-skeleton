"""The Bridge Agent's releases (ADR-0169): the order of versions, which machine a release is for, where an agent stands
in a rollout, and what a manifest must say. The relay and the agent answer alike in Go
(``packages/go/bridge_protocol/release.go``); all are tested against ``contracts/examples/bridge/releases.json``.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterator
from typing import Final
from uuid import UUID

from google.protobuf.message import DecodeError

from dcs_contracts.bridge.v1 import bridge_pb2 as pb

VERSION: Final = re.compile(r"[0-9]{1,4}\.[0-9]{1,4}\.[0-9]{1,4}(-[0-9A-Za-z.]{1,32})?")
MAX_FILES: Final = 20
MAX_SIZE: Final = 512 << 20

type Order = tuple[tuple[int, ...], bool, tuple[tuple[int, int, str], ...]]


class ReleaseError(ValueError):
    """A manifest that is not one: the message says why, for staff."""


def order(version: str) -> Order:
    """What sorts versions as semver does: 1.2.0-rc.2, 1.2.0-rc.10, 1.2.0, 1.10.0."""
    numbers, _, candidate = version.partition("-")
    return (
        tuple(int(n) for n in numbers.split(".")),
        not candidate,  # 1.2.0 comes after 1.2.0-rc.1
        tuple(_part(p) for p in candidate.split(".")),
    )


def _part(part: str) -> tuple[int, int, str]:
    # a number comes before a word
    return (0, int(part), "") if part.isascii() and part.isdigit() else (1, 0, part)


def suits(release: pb.ReleaseManifest, version: str, os: str, architecture: str) -> bool:
    """Whether the release may replace ``version`` on a machine (``windows`` | ``linux``, ``amd64`` | ``arm64``)."""
    return order(release.replaces_from) <= order(version) < order(release.version) and any(
        (one_os, one_architecture) == (os, architecture) for one_os, one_architecture, _ in files(release)
    )


def files(release: pb.ReleaseManifest) -> Iterator[tuple[str, str, pb.ReleaseFile]]:
    """The release's files, by the system and the processor each is for."""
    for file in release.files:
        yield (
            pb.OperatingSystem.Name(file.os).removeprefix("OPERATING_SYSTEM_").lower(),
            pb.Architecture.Name(file.architecture).removeprefix("ARCHITECTURE_").lower(),
            file,
        )


def place(version: str, agent: UUID) -> int:
    """Where an agent stands in a release's rollout, from 0 to 99: at 5%, the agents below 5 are offered it."""
    return int.from_bytes(hashlib.sha256(version.encode() + b"|" + agent.bytes).digest()[:4], "big") % 100


def read(manifest: bytes) -> pb.ReleaseManifest:
    """The manifest in the bytes that were signed. ``ReleaseError`` for one the contract, or good sense, refuses."""
    try:
        release = pb.ReleaseManifest.FromString(manifest)
    except DecodeError:
        raise ReleaseError("it is not a release manifest") from None
    if not VERSION.fullmatch(release.version) or not VERSION.fullmatch(release.replaces_from):
        raise ReleaseError("its versions are not versions")
    if order(release.replaces_from) >= order(release.version):
        raise ReleaseError("it may replace no version before it")
    if not release.HasField("released_at"):
        raise ReleaseError("it does not say when it was released")
    if not 1 <= len(release.files) <= MAX_FILES:
        raise ReleaseError(f"it has no file, or more than {MAX_FILES}")
    machines = set()
    for file in release.files:
        if not file.os or not file.architecture or not _known(file):
            raise ReleaseError("one of its files is for no machine DCS knows")
        if len(file.sha256) != hashlib.sha256().digest_size or not 1 <= file.size_bytes <= MAX_SIZE:
            raise ReleaseError("one of its files has no SHA-256, or no size")
        machines.add((file.os, file.architecture))
    if len(machines) != len(release.files):
        raise ReleaseError("it has two files for one kind of machine")
    return release


def _known(file: pb.ReleaseFile) -> bool:
    return file.os in pb.OperatingSystem.values() and file.architecture in pb.Architecture.values()

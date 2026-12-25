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
# An installer's name (ADR-0181), and the system each kind of installer is for
INSTALLER: Final = re.compile(r"(?=.{1,100}\Z)[A-Za-z0-9][A-Za-z0-9._-]*\.(?P<kind>msi|deb|rpm)")
KINDS: Final = {"msi": "windows", "deb": "linux", "rpm": "linux"}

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
        yield (*_machine(file), file)


def installers(release: pb.ReleaseManifest) -> Iterator[tuple[str, str, str, pb.ReleaseInstaller]]:
    """The release's installers, by the system, the processor and the kind (``msi`` | ``deb`` | ``rpm``) of each."""
    for one in release.installers:
        yield (*_machine(one), one.name.rpartition(".")[2], one)


def _machine(file: pb.ReleaseFile | pb.ReleaseInstaller) -> tuple[str, str]:
    return (
        pb.OperatingSystem.Name(file.os).removeprefix("OPERATING_SYSTEM_").lower(),
        pb.Architecture.Name(file.architecture).removeprefix("ARCHITECTURE_").lower(),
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
    if len(release.installers) > MAX_FILES:
        raise ReleaseError(f"it has more than {MAX_FILES} installers")
    everything: list[pb.ReleaseFile | pb.ReleaseInstaller] = [*release.files, *release.installers]
    for file in everything:
        if not file.os or not file.architecture or not _known(file):
            raise ReleaseError("one of its files is for no machine DCS knows")
        if len(file.sha256) != hashlib.sha256().digest_size or not 1 <= file.size_bytes <= MAX_SIZE:
            raise ReleaseError("one of its files has no SHA-256, or no size")
    machines = {(file.os, file.architecture) for file in release.files}
    if len(machines) != len(release.files):
        raise ReleaseError("it has two files for one kind of machine")
    kinds = set()
    for one in release.installers:
        named = INSTALLER.fullmatch(one.name)
        if named is None or KINDS[named["kind"]] != _machine(one)[0]:
            raise ReleaseError("one of its installers is not named as one for its system")
        if (one.os, one.architecture) not in machines:
            raise ReleaseError("one of its installers brings a program it does not have")
        kinds.add((one.os, one.architecture, named["kind"]))
    if len(kinds) != len(release.installers) or len({i.name for i in release.installers}) != len(kinds):
        raise ReleaseError("it has two installers of one kind for one kind of machine, or two of one name")
    return release


def _known(file: pb.ReleaseFile | pb.ReleaseInstaller) -> bool:
    return file.os in pb.OperatingSystem.values() and file.architecture in pb.Architecture.values()

"""The Bridge Agent's releases in Python (ADR-0169): the same answers as Go's on the shared examples, and what a
manifest must say to be taken."""

from __future__ import annotations

import itertools
import json
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

from dcs_contracts.bridge.releases import ReleaseError, files, installers, order, place, read, suits
from dcs_contracts.bridge.v1 import bridge_pb2 as pb

EXAMPLES = json.loads(
    (Path(__file__).parents[4] / "contracts/examples/bridge/releases.json").read_text(encoding="utf-8")
)
OS = {"windows": pb.OPERATING_SYSTEM_WINDOWS, "linux": pb.OPERATING_SYSTEM_LINUX}
ARCHITECTURE = {"amd64": pb.ARCHITECTURE_AMD64, "arm64": pb.ARCHITECTURE_ARM64}


def release(**changes: Any) -> pb.ReleaseManifest:
    given = EXAMPLES["release"]
    made = pb.ReleaseManifest(version=given["version"], replaces_from=given["replaces_from"])
    made.released_at.FromJsonString("2026-12-24T10:00:00Z")
    for n, (os, architecture) in enumerate(given["files"]):
        made.files.add(
            os=OS[os], architecture=ARCHITECTURE[architecture], sha256=bytes([n]) * 32, size_bytes=1000 + n
        )
    made.installers.add(
        os=pb.OPERATING_SYSTEM_WINDOWS,
        architecture=pb.ARCHITECTURE_AMD64,
        name=f"DCS-Bridge-{given['version']}-x64.msi",
        sha256=b"\x07" * 32,
        size_bytes=2000,
    )
    for name, value in changes.items():
        setattr(made, name, value)
    return made


def test_versions_are_ordered_as_the_agent_orders_them() -> None:
    for a, b in itertools.pairwise(EXAMPLES["ascending"]):
        assert order(a) < order(b), (a, b)
    for a, b in EXAMPLES["same"]:
        assert order(a) == order(b), (a, b)


@pytest.mark.parametrize("one", EXAMPLES["suits"], ids=[s["about"] for s in EXAMPLES["suits"]])
def test_which_machine_a_release_is_for(one: dict[str, Any]) -> None:
    machine = one.get("os", "windows"), one.get("architecture", "amd64")
    assert suits(release(), one["version"], *machine) is one["suits"]


@pytest.mark.parametrize(
    "one", EXAMPLES["places"], ids=[f"{p['version']} {p['place']}" for p in EXAMPLES["places"]]
)
def test_where_an_agent_stands_in_a_rollout(one: dict[str, Any]) -> None:
    assert place(one["version"], UUID(one["agent"])) == one["place"]


def test_a_good_manifest_is_read() -> None:
    found = read(release().SerializeToString())
    assert found == release()
    assert [(os, architecture) for os, architecture, _ in files(found)] == [
        tuple(f) for f in EXAMPLES["release"]["files"]
    ]
    ((os, architecture, kind, installer),) = installers(found)
    assert (os, architecture, kind) == ("windows", "amd64", "msi")
    assert installer.name.endswith("-x64.msi")
    found.ClearField("installers")  # one without installers is for the computers that have the agent
    assert read(found.SerializeToString()) == found


def broken(change: str) -> pb.ReleaseManifest:
    made = release()
    match change:
        case "no release date":
            made.ClearField("released_at")
        case "no files":
            made.ClearField("files")
        case "no system":
            made.files[0].os = pb.OPERATING_SYSTEM_UNSPECIFIED
        case "an unknown processor":
            made.files[0].architecture = 99  # type: ignore[assignment]
        case "a short hash":
            made.files[0].sha256 = b"\x01" * 20
        case "an empty file":
            made.files[0].size_bytes = 0
        case "two files for one machine":
            made.files.append(made.files[0])
        case "too many files":
            for _ in range(20):
                made.files.append(made.files[0])
        case "too many installers":
            for _ in range(20):
                made.installers.append(made.installers[0])
        case "an installer without a hash":
            made.installers[0].sha256 = b""
        case "a name that is a path":
            made.installers[0].name = "../DCS-Bridge.msi"
        case "a name that is an address":
            made.installers[0].name = "https://example.com/DCS-Bridge.msi"
        case "a name longer than a system keeps":
            made.installers[0].name = "D" * 97 + ".msi"
        case "a name and a new line":
            made.installers[0].name += "\n"
        case "no installer's name":
            made.installers[0].name = "DCS-Bridge.exe"
        case "another system's installer":
            made.installers[0].name = "DCS-Bridge.deb"
        case "an installer without its program":
            made.installers[0].architecture = pb.ARCHITECTURE_ARM64
        case "two installers for one machine":
            made.installers.append(made.installers[0])
            made.installers[1].name = "DCS-Bridge-again.msi"
        case "two installers of one name":
            made.installers.append(made.installers[0])
            made.installers[1].os = made.installers[0].os = pb.OPERATING_SYSTEM_LINUX
            made.installers[1].architecture = pb.ARCHITECTURE_ARM64
            made.installers[1].name = made.installers[0].name = "dcs-bridge.deb"
        case _:
            raise AssertionError(change)
    return made


@pytest.mark.parametrize(
    "bad",
    [
        pytest.param(b"\xff\xff", id="not a message"),
        pytest.param(b"", id="nothing"),
        *(
            pytest.param(broken(change).SerializeToString(), id=change)
            for change in (
                "no release date",
                "no files",
                "no system",
                "an unknown processor",
                "a short hash",
                "an empty file",
                "two files for one machine",
                "too many files",
                "too many installers",
                "an installer without a hash",
                "a name that is a path",
                "a name that is an address",
                "a name longer than a system keeps",
                "a name and a new line",
                "no installer's name",
                "another system's installer",
                "an installer without its program",
                "two installers for one machine",
                "two installers of one name",
            )
        ),
        pytest.param(release(version="1.2").SerializeToString(), id="not a version"),
        pytest.param(release(version="1.2.0\n").SerializeToString(), id="a version and a new line"),
        pytest.param(release(replaces_from="").SerializeToString(), id="replaces nothing named"),
        pytest.param(release(replaces_from="1.2.0").SerializeToString(), id="replaces itself"),
    ],
)
def test_a_manifest_that_says_too_little_is_refused(bad: bytes) -> None:
    with pytest.raises(ReleaseError):
        read(bad)

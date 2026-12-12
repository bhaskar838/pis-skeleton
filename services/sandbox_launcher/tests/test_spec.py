"""The one request the launcher accepts (ADR-0086): its shape, and the rules checked before anything starts."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from sandbox_launcher.settings import LauncherSettings
from sandbox_launcher.spec import RunSpec, problems

DRP_VERSION = "drp_" + "0" * 32


def check(settings: LauncherSettings, doc: dict[str, Any]) -> list[str]:
    return problems(RunSpec.model_validate(doc), settings)


def test_a_valid_request_has_no_problems(
    settings: LauncherSettings, make_spec: Any, make_request: Any
) -> None:
    assert check(settings, make_spec()) == []
    assert check(settings, make_spec(db=False)) == []
    with_drp = make_spec(request=make_request(drp_version=DRP_VERSION), drp={"datasets": []})
    assert check(settings, with_drp) == []


@pytest.mark.parametrize(
    "change",
    [
        {"extra": 1},
        {"run_id": "run_123"},
        {"image": {"repository": "tools/ref.echo", "digest": "latest"}},
        {"image": {"repository": "Tools/Echo", "digest": "sha256:" + "a" * 64}},
        {"image": {"repository": "tools/x", "digest": "sha256:" + "a" * 64, "tag": "latest"}},
        {"limits": {"cpus": 0, "memory_mib": 512, "timeout_s": 60, "out_mib": 8}},
        {"limits": {"cpus": 1, "memory_mib": 512, "timeout_s": 60, "out_mib": 8, "privileged": True}},
        {"db": {"host": "postgres", "port": 5432, "dbname": "x", "user": "u", "password": "short"}},
        {"db": {"host": "postgres", "port": 5432, "dbname": "Bad-Name", "user": "u", "password": "p" * 20}},
        {"mounts": ["/:/host"]},
        {"env": ["X=1"]},
    ],
)
def test_anything_else_is_refused_by_shape(make_spec: Any, change: dict[str, Any]) -> None:
    doc = make_spec() | change
    with pytest.raises(ValidationError):
        RunSpec.model_validate(doc)


def test_limits_stay_under_the_launchers_ceilings(settings: LauncherSettings, make_spec: Any) -> None:
    doc = make_spec(limits={"cpus": 64, "memory_mib": 999999, "timeout_s": 99999, "out_mib": 99999})
    assert check(settings, doc) == [
        "/limits/cpus: above the launcher's ceiling",
        "/limits/memory_mib: above the launcher's ceiling",
        "/limits/timeout_s: above the launcher's ceiling",
        "/limits/out_mib: above the launcher's ceiling",
    ]


def test_the_request_must_be_a_valid_run_request_for_this_run(
    settings: LauncherSettings, make_spec: Any, make_request: Any
) -> None:
    other = make_spec(request=make_request("run_" + "f" * 32))
    assert check(settings, other) == ["/request/run_id: not this run"]
    broken = make_request()
    del broken["tool"]
    broken["eri_version"] = "9.9"
    found = check(settings, make_spec(request=broken))
    assert "/request: required" in found and any(p.startswith("/request/eri_version") for p in found)
    assert all("9.9" not in p for p in found)


def test_a_drp_comes_exactly_when_the_request_names_one(
    settings: LauncherSettings, make_spec: Any, make_request: Any
) -> None:
    rule = "/drp: given exactly when the request names a DRP snapshot"
    assert check(settings, make_spec(drp={"x": 1})) == [rule]
    assert check(settings, make_spec(request=make_request(drp_version=DRP_VERSION))) == [rule]


def test_sizes_are_capped(settings: LauncherSettings, make_spec: Any, make_request: Any) -> None:
    request = make_request(drp_version=DRP_VERSION)
    big = {"blob": "x" * (settings.in_mib * 1024 * 1024)}
    assert check(settings, make_spec(request=request, drp=big)) == ["/drp: larger than /dcs/in allows"]
    request = make_request()
    request["params"] = {"note": "y" * 70_000}
    assert "/request: larger than 64 KiB" in check(settings, make_spec(request=request))


def test_the_database_is_one_the_launcher_may_reach(settings: LauncherSettings, make_spec: Any) -> None:
    doc = make_spec()
    doc["db"]["host"], doc["db"]["port"] = "169.254.169.254", 80
    found = check(settings, doc)
    assert found == ["/db/host: not a database host this launcher may reach", "/db/port: not an allowed port"]
    assert all("169.254" not in p for p in found)


def test_the_password_is_never_shown(make_spec: Any) -> None:
    spec = RunSpec.model_validate(make_spec())
    assert "p@ss" not in repr(spec) and "p@ss" not in str(spec.model_dump())
    assert spec.key == "0" * 31 + "1"

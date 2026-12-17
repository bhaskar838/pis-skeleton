"""The sandbox's shape (plan D5, ADR-0086), field by field: what the tool container may and may not have."""

from __future__ import annotations

from typing import Any
from urllib.parse import unquote, urlsplit

import pytest

from sandbox_launcher import shape
from sandbox_launcher.runs import sidecar_source
from sandbox_launcher.settings import LauncherSettings
from sandbox_launcher.spec import RunSpec

MIB = 1024 * 1024
ADDRESS = "172.30.0.2"  # the sidecar's, on the run's network


def spec(make_spec: Any, **kw: Any) -> RunSpec:
    return RunSpec.model_validate(make_spec(**kw))


def test_the_tool_runs_its_image_by_digest_locked_down(settings: LauncherSettings, make_spec: Any) -> None:
    s = spec(make_spec)
    body = shape.tool(settings, s, ADDRESS)
    host = body["HostConfig"]
    assert body["Image"] == f"registry.test:5000/tools/ref.echo@{s.image.digest}"
    assert "Entrypoint" not in body and "Cmd" not in body and "WorkingDir" not in body  # the image's own
    assert body["User"] == "10001:10001" and body["Tty"] is False and body["OpenStdin"] is False
    assert host["ReadonlyRootfs"] is True and host["Privileged"] is False
    assert host["CapDrop"] == ["ALL"] and "CapAdd" not in host
    assert host["SecurityOpt"] == ["no-new-privileges:true"]
    assert host["Memory"] == host["MemorySwap"] == 512 * MIB  # no swap
    assert host["NanoCpus"] == 1_000_000_000 and host["PidsLimit"] == settings.pids
    assert host["Ulimits"] == [{"Name": "nofile", "Soft": 1024, "Hard": 1024}]
    assert host["IpcMode"] == "private" and host["ShmSize"] == 16 * MIB
    assert host["Tmpfs"] == {"/tmp": "rw,nosuid,nodev,noexec,size=64m,mode=1777"}  # noqa: S108
    assert host["Mounts"] == [
        {
            "Type": "volume",
            "Source": f"dcs-run-{s.key}-in",
            "Target": "/dcs/in",
            "ReadOnly": True,
            "VolumeOptions": {"NoCopy": True},
        },
        {
            "Type": "volume",
            "Source": f"dcs-run-{s.key}-out",
            "Target": "/dcs/out",
            "ReadOnly": False,
            "VolumeOptions": {"NoCopy": True},
        },
        {
            "Type": "tmpfs",
            "Target": "/dcs/models/ref.echo/0.1.0",  # the request's tool: its own models only
            "ReadOnly": True,
            "TmpfsOptions": {"SizeBytes": 65536, "Mode": 0o555},
        },
    ]
    assert "Binds" not in host and "Devices" not in host and "PortBindings" not in host
    assert host["PublishAllPorts"] is False and host["RestartPolicy"] == {"Name": "no"}
    assert host["LogConfig"]["Config"] == {"max-size": "1m", "max-file": "1"}
    assert "Runtime" not in host  # runc: the daemon's default
    assert body["Labels"] == {"dcs.launcher": "t", "dcs.run": s.key, "dcs.role": "tool"}


def test_a_tool_that_reads_the_database_gets_one_variable_and_the_runs_network(
    settings: LauncherSettings, make_spec: Any
) -> None:
    s = spec(make_spec)
    body = shape.tool(settings, s, ADDRESS)
    assert body["HostConfig"]["NetworkMode"] == f"dcs-run-{s.key}" and body["NetworkDisabled"] is False
    # ``db`` is the sidecar's address in /etc/hosts: Docker's DNS is out of gVisor's reach (ADR-0113)
    assert body["HostConfig"]["ExtraHosts"] == ["db:172.30.0.2"]
    (env,) = body["Env"]
    name, _, dsn = env.partition("=")
    url = urlsplit(dsn)
    assert name == "DCS_DB_DSN" and (url.scheme, url.hostname, url.port, url.path) == (
        "postgresql",
        "db",
        5432,
        "/t_0123456789",
    )
    assert unquote(url.username or "") == "t_0123456789_run_1"
    assert unquote(url.password or "") == "p@ss/word:with#odd&chars"  # quoted, so no character breaks the URL


def test_a_tool_that_reads_nothing_has_no_network_and_no_environment(
    settings: LauncherSettings, make_spec: Any
) -> None:
    body = shape.tool(settings, spec(make_spec, db=False))
    assert (
        body["Env"] == [] and body["NetworkDisabled"] is True and body["HostConfig"]["NetworkMode"] == "none"
    )
    assert "ExtraHosts" not in body["HostConfig"]
    with pytest.raises(ValueError, match="sidecar's address"):
        shape.tool(settings, spec(make_spec, db=False), ADDRESS)
    with pytest.raises(ValueError, match="sidecar's address"):
        shape.tool(settings, spec(make_spec))
    side = shape.sidecar(settings, spec(make_spec, db=False), "pass")
    assert (
        side["Cmd"] == [] and side["HostConfig"]["NetworkMode"] == "none" and "NetworkingConfig" not in side
    )


def test_the_sidecars_address_is_its_address_on_the_runs_network(make_spec: Any) -> None:
    key = spec(make_spec).key
    run_net, databases = {"IPAddress": ADDRESS}, {"IPAddress": "172.18.0.9"}
    both = {"NetworkSettings": {"Networks": {f"dcs-run-{key}": run_net, "dcs-pis_default": databases}}}
    assert shape.sidecar_address(both, key) == ADDRESS  # never its address on the databases' network
    assert (
        shape.sidecar_address({"NetworkSettings": {"Networks": {"dcs-pis_default": databases}}}, key) is None
    )
    assert (
        shape.sidecar_address({"NetworkSettings": {"Networks": {f"dcs-run-{key}": {"IPAddress": ""}}}}, key)
        is None
    )
    assert shape.sidecar_address({}, key) is None


def test_gvisor_where_the_host_has_it(make_spec: Any) -> None:
    gvisor = LauncherSettings(runtime="runsc")
    assert shape.tool(gvisor, spec(make_spec), ADDRESS)["HostConfig"]["Runtime"] == "runsc"


def test_the_volumes_are_capped_tmpfs_owned_by_the_tool_user(
    settings: LauncherSettings, make_spec: Any
) -> None:
    s = spec(make_spec)
    out = shape.volume(settings, s.key, "v-out", 8, writable_by_tool=True)
    assert out["Driver"] == "local" and out["DriverOpts"] == {
        "type": "tmpfs",
        "device": "tmpfs",
        "o": "size=8m,uid=10001,gid=10001,mode=0700,nosuid,nodev,noexec",
    }
    assert shape.volume(settings, s.key, "v-in", 16, writable_by_tool=False)["DriverOpts"]["o"].startswith(
        "size=16m,uid=10001,gid=10001,mode=0755"
    )


def test_the_runs_network_has_no_way_out(settings: LauncherSettings, make_spec: Any) -> None:
    body = shape.network(settings, spec(make_spec).key)
    assert body["Internal"] is True and body["Attachable"] is False and body["EnableIPv6"] is False


def test_the_sidecar_relays_one_database_and_answers_as_db(
    settings: LauncherSettings, make_spec: Any
) -> None:
    s = spec(make_spec)
    body = shape.sidecar(settings, s, sidecar_source())
    host = body["HostConfig"]
    assert body["Image"] == settings.sidecar_image and body["User"] == "10001:10001"
    assert body["Entrypoint"][:3] == ["python3", "-I", "-c"] and "import asyncio" in body["Entrypoint"][3]
    assert body["Cmd"] == ["postgres:5432", "5432"] and body["Env"] == []
    assert body["NetworkingConfig"] == {"EndpointsConfig": {f"dcs-run-{s.key}": {"Aliases": ["db"]}}}
    assert host["ReadonlyRootfs"] is True and host["CapDrop"] == ["ALL"] and host["Memory"] == 64 * MIB
    assert host["Mounts"] == [
        {
            "Type": "volume",
            "Source": f"dcs-run-{s.key}-in",
            "Target": "/run/dcs/in",
            "ReadOnly": False,
            "VolumeOptions": {"NoCopy": True},
        },
        {
            "Type": "volume",
            "Source": f"dcs-run-{s.key}-out",
            "Target": "/run/dcs/out",
            "ReadOnly": True,
            "VolumeOptions": {"NoCopy": True},
        },
    ]
    assert "p@ss" not in str(body)  # the password goes to the tool only


@pytest.mark.parametrize("cpus", [0.5, 2.0])
def test_cpus_become_nano_cpus(settings: LauncherSettings, make_spec: Any, cpus: float) -> None:
    doc = make_spec()
    doc["limits"]["cpus"] = cpus
    assert shape.tool(settings, RunSpec.model_validate(doc), ADDRESS)["HostConfig"]["NanoCpus"] == int(
        cpus * 1e9
    )

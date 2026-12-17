"""The sandbox's shape on Kubernetes (P3-T7e2, ADR-0114), field by field: the run's Job, NetworkPolicy and Secret."""

from __future__ import annotations

import base64
import json
from typing import Any
from urllib.parse import unquote, urlsplit

import pytest

from sandbox_launcher import k8s
from sandbox_launcher.runs import sidecar_source
from sandbox_launcher.settings import LauncherSettings
from sandbox_launcher.spec import RunSpec

ADDRESS = "10.0.0.7"  # the database's, as the launcher resolved it


def spec(make_spec: Any, **kw: Any) -> RunSpec:
    return RunSpec.model_validate(make_spec(**kw))


@pytest.fixture
def kube_settings() -> LauncherSettings:
    return LauncherSettings(
        backend="kubernetes",
        registry="registry.test:5000",
        db_hosts=["postgres"],
        instance="t",
        k8s_namespace="dcs-tools",
        keep_s=600,
    )


def pod_of(job: dict[str, Any]) -> dict[str, Any]:
    found: dict[str, Any] = job["spec"]["template"]["spec"]
    return found


def test_the_job_runs_the_tool_by_digest_under_gvisor_with_nothing_of_the_cluster(
    kube_settings: LauncherSettings, make_spec: Any
) -> None:
    s = spec(make_spec)
    job = k8s.job(kube_settings, s, "pass", ADDRESS)
    labels = {"dcs.launcher": "t", "dcs.run": s.key, "dcs.role": "run"}
    assert job["metadata"] == {"name": f"dcs-run-{s.key}", "namespace": "dcs-tools", "labels": labels}
    assert job["spec"]["backoffLimit"] == 0  # a run is tried once here; the tool runner decides retries
    assert (
        job["spec"]["activeDeadlineSeconds"] == 60 + 600 + 300
    )  # past the timeout and keep time: the launcher's net
    assert job["spec"]["template"]["metadata"]["labels"] == labels
    pod = pod_of(job)
    assert pod["runtimeClassName"] == "gvisor" and pod["restartPolicy"] == "Never"
    assert pod["automountServiceAccountToken"] is False and pod["enableServiceLinks"] is False
    assert pod["dnsPolicy"] == "None" and pod["dnsConfig"] == {"nameservers": ["127.0.0.1"]}  # no DNS at all
    assert pod["hostAliases"] == [{"ip": ADDRESS, "hostnames": ["db"]}]
    assert pod["securityContext"] == {
        "runAsUser": 10001,
        "runAsGroup": 10001,
        "runAsNonRoot": True,
        "fsGroup": 10001,
        "seccompProfile": {"type": "RuntimeDefault"},
    }
    assert "hostNetwork" not in pod and "hostPID" not in pod and "hostIPC" not in pod
    assert "serviceAccountName" not in pod and "nodeSelector" not in pod and "tolerations" not in pod
    [check] = pod["initContainers"]
    assert check["name"] == "policy" and check["command"][-1] == "1.1.1.1:443"
    assert [c["name"] for c in pod["containers"]] == ["keeper", "tool"]

    tool = pod["containers"][1]
    assert tool["image"] == f"registry.test:5000/tools/ref.echo@{s.image.digest}"
    assert "command" not in tool and "args" not in tool and "workingDir" not in tool  # the image's own
    assert tool["securityContext"] == {
        "runAsUser": 10001,
        "runAsGroup": 10001,
        "runAsNonRoot": True,
        "readOnlyRootFilesystem": True,
        "allowPrivilegeEscalation": False,
        "privileged": False,
        "capabilities": {"drop": ["ALL"]},
        "seccompProfile": {"type": "RuntimeDefault"},
    }
    assert tool["resources"] == {
        "requests": {"cpu": "1000m", "memory": "512Mi"},
        "limits": {"cpu": "1000m", "memory": "512Mi"},
    }
    assert tool["volumeMounts"] == [
        {"name": "in", "mountPath": "/dcs/in", "readOnly": True},
        {"name": "out", "mountPath": "/dcs/out"},
        {"name": "tmp", "mountPath": "/tmp"},  # noqa: S108
        {"name": "models", "mountPath": "/dcs/models/ref.echo/0.1.0", "readOnly": True},
        {"name": "shm", "mountPath": "/dev/shm"},  # noqa: S108
    ]
    assert tool["env"] == [
        {"name": "DCS_DB_DSN", "valueFrom": {"secretKeyRef": {"name": f"dcs-run-{s.key}", "key": "dsn"}}}
    ]
    assert "p@ss" not in json.dumps(job)  # the password is in the Secret only

    keeper = pod["containers"][0]
    assert keeper["image"] == kube_settings.sidecar_image and keeper["command"][:3] == ["python3", "-I", "-c"]
    assert keeper["volumeMounts"] == [{"name": "out", "mountPath": "/run/dcs/out", "readOnly": True}]
    assert keeper["securityContext"] == tool["securityContext"]


def test_the_runs_volumes_are_capped_memory_and_its_inputs_never_the_dsn(
    kube_settings: LauncherSettings, make_spec: Any
) -> None:
    s = spec(make_spec, drp={"cbm_version": "0.15"})
    s.request["drp_snapshot_version"] = "v1"
    volumes = {v["name"]: v for v in pod_of(k8s.job(kube_settings, s, "pass", ADDRESS))["volumes"]}
    assert volumes["in"]["secret"] == {
        "secretName": f"dcs-run-{s.key}",
        "defaultMode": 0o444,
        "items": [{"key": "request.json", "path": "request.json"}, {"key": "drp.json", "path": "drp.json"}],
    }
    assert volumes["out"]["emptyDir"] == {"medium": "Memory", "sizeLimit": "8Mi"}
    assert volumes["tmp"]["emptyDir"] == {"medium": "Memory", "sizeLimit": "64Mi"}
    assert volumes["models"]["emptyDir"] == {"medium": "Memory", "sizeLimit": "64Ki"}
    assert volumes["shm"]["emptyDir"] == {"medium": "Memory", "sizeLimit": "16Mi"}


def test_a_run_that_reads_nothing_gets_no_address_no_variable_and_no_egress(
    kube_settings: LauncherSettings, make_spec: Any
) -> None:
    s = spec(make_spec, db=False)
    pod = pod_of(k8s.job(kube_settings, s, "pass", None))
    assert "hostAliases" not in pod and "env" not in pod["containers"][1]
    assert k8s.network_policy(kube_settings, s, None)["spec"]["egress"] == []
    assert set(k8s.secret(kube_settings, s)["data"]) == {"request.json"}
    with pytest.raises(ValueError, match="needs its address"):
        k8s.job(kube_settings, s, "pass", ADDRESS)
    with pytest.raises(ValueError, match="needs its address"):
        k8s.network_policy(kube_settings, s, ADDRESS)
    with pytest.raises(ValueError, match="needs its address"):
        k8s.job(kube_settings, spec(make_spec), "pass", None)


def test_the_policy_allows_nothing_in_and_only_the_database_out(
    kube_settings: LauncherSettings, make_spec: Any
) -> None:
    s = spec(make_spec)
    policy = k8s.network_policy(kube_settings, s, ADDRESS)
    assert policy["metadata"]["name"] == f"dcs-run-{s.key}" and policy["metadata"]["namespace"] == "dcs-tools"
    assert policy["spec"] == {
        "podSelector": {"matchLabels": {"dcs.launcher": "t", "dcs.run": s.key}},
        "policyTypes": ["Ingress", "Egress"],
        "ingress": [],
        "egress": [
            {"to": [{"ipBlock": {"cidr": "10.0.0.7/32"}}], "ports": [{"protocol": "TCP", "port": 5432}]}
        ],
    }


def test_the_secret_holds_the_inputs_and_the_dsn_to_db(
    kube_settings: LauncherSettings, make_spec: Any
) -> None:
    doc = make_spec()
    doc["db"]["port"] = 6432
    s = RunSpec.model_validate(doc)
    body = k8s.secret(kube_settings, s)
    assert body["type"] == "Opaque" and body["immutable"] is True
    data = {k: base64.b64decode(v).decode() for k, v in body["data"].items()}
    assert json.loads(data["request.json"]) == s.request
    url = urlsplit(data["dsn"])
    assert (url.scheme, url.hostname, url.port, url.path) == ("postgresql", "db", 6432, "/t_0123456789")
    assert unquote(url.password or "") == "p@ss/word:with#odd&chars"


def test_the_node_pool_and_the_probe_come_from_the_settings(make_spec: Any) -> None:
    pool = LauncherSettings(
        backend="kubernetes",
        k8s_node_selector={"dcs.io/pool": "sandbox"},
        k8s_tolerations=[{"key": "dcs.io/sandbox", "operator": "Exists", "effect": "NoSchedule"}],
        k8s_egress_probe=None,
        k8s_runtime_class="gvisor-arm",
    )
    pod = pod_of(k8s.job(pool, spec(make_spec, db=False), sidecar_source(), None))
    assert pod["nodeSelector"] == {"dcs.io/pool": "sandbox"}
    assert pod["tolerations"] == [{"key": "dcs.io/sandbox", "operator": "Exists", "effect": "NoSchedule"}]
    assert "initContainers" not in pod and pod["runtimeClassName"] == "gvisor-arm"

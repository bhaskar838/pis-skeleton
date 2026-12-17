"""The sandbox's shape on Kubernetes (P3-T7e2, ADR-0114) as API bodies. Pure functions: the tests read them field by
field. The Docker shape (``shape.py``) is the reference; what differs, and why, is said here.

A run is three objects in the launcher's namespace, each named ``dcs-run-<key>`` and labelled as the Docker
backend's are:

- a Secret: ``request.json`` and, when the run has one, ``drp.json`` (the tool's ``/dcs/in``, read-only files), and
  the DSN when the run reads the database (the tool's one variable). A Secret, not a pod field: nothing of it shows
  in the pod's spec.
- a NetworkPolicy on the run's pod: no ingress, and no egress but the database's address and port when the run
  reads the database. A pod is one network namespace, so there is no relay between the tool and the database as
  in Docker: the policy is the boundary, and the run's login what it may do there (ADR-0087).
- a Job (no retries; a deadline past the run's timeout and keep time, in case the launcher is gone) whose pod runs
  under the RuntimeClass this launcher names (gVisor), as uid 10001, with no service account token, no service
  links, no DNS server (``db`` is a ``hostAliases`` entry: the database's address, resolved by the launcher), on the
  sandbox node pool:

  - ``policy`` (an init container, the plain Python image): an address outside the cluster must not answer. A
    policy is applied a moment after its pod appears, and the pod's containers share one network namespace, so this
    proves it holds for this pod before anything else starts; when it does not, the pod fails and the tool never
    runs. Skipped when the launcher names no such address.
  - ``keeper``: the launcher's own stdlib script (``sidecar.py``, holding) in the same image. It holds ``/dcs/out``
    (read-only) so the launcher can read it after the tool ends (``exec``: ``tar``).
  - ``tool``: the tool's image by digest, its own entrypoint, read-only root, no capabilities, no privilege gain,
    CPU and memory (requests = limits), ``/dcs/in`` read-only, ``/dcs/out`` (memory-backed, capped at ``out_mib``),
    a small ``/tmp``, its own empty model directory read-only, a small ``/dev/shm``.

  The process cap is the node's (``--pod-max-pids`` on the kubelet), and the pod's IPC namespace is shared by its two
  containers: Kubernetes sets neither per container.
"""

from __future__ import annotations

import base64
import json
from typing import Any, Final
from urllib.parse import quote

from dcs_contracts.tool_run_request import DSN_ENV, IN_DIR, OUT_DIR
from sandbox_launcher import shape
from sandbox_launcher.settings import LauncherSettings
from sandbox_launcher.spec import RunSpec

KEEPER: Final = "keeper"
TOOL: Final = "tool"
KEEPER_OUT: Final = "/run/dcs/out"
KEEPER_CPU: Final = "250m"
KEEPER_MEMORY: Final = "64Mi"
SHM: Final = "16Mi"
MODELS_STUB: Final = "64Ki"
DEADLINE_SLACK_S: Final = 300
POLICY: Final = "policy"
# The init container's check: an address outside the cluster must stop answering within 20 s; else it fails.
EGRESS_CHECK: Final = """
import socket, sys, time
host, _, port = sys.argv[1].rpartition(":")
deadline = time.monotonic() + 20
while True:
    try:
        socket.create_connection((host, int(port)), timeout=2).close()
    except OSError:
        sys.exit(0)
    if time.monotonic() > deadline:
        sys.exit(1)
    time.sleep(1)
"""


def name(key: str) -> str:
    return f"dcs-run-{key}"


def _meta(settings: LauncherSettings, key: str, role: str) -> dict[str, Any]:
    return {
        "name": name(key),
        "namespace": settings.k8s_namespace,
        "labels": shape.labels(settings, key, role),
    }


def dsn(spec: RunSpec) -> str:
    """The run's own login at ``db``, the database's address in the pod's hosts file."""
    assert spec.db is not None  # noqa: S101 - only called for runs that read the database
    password = quote(spec.db.password.get_secret_value(), safe="")
    user = quote(spec.db.user, safe="")
    return f"postgresql://{user}:{password}@{shape.DB_ALIAS}:{spec.db.port}/{spec.db.dbname}"


def _b64(data: str) -> str:
    return base64.b64encode(data.encode()).decode()


def secret(settings: LauncherSettings, spec: RunSpec) -> dict[str, Any]:
    data = {"request.json": _b64(json.dumps(spec.request))}
    if spec.drp is not None:
        data["drp.json"] = _b64(json.dumps(spec.drp))
    if spec.db is not None:
        data["dsn"] = _b64(dsn(spec))
    return {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": _meta(settings, spec.key, "inputs"),
        "type": "Opaque",
        "immutable": True,
        "data": data,
    }


def network_policy(settings: LauncherSettings, spec: RunSpec, db_address: str | None) -> dict[str, Any]:
    """No ingress; egress to the database's address and port only, when the run reads the database."""
    if (spec.db is None) != (db_address is None):
        raise ValueError("a run that reads the database needs its address, and only such a run")
    egress: list[dict[str, Any]] = []
    if spec.db is not None:
        egress.append(
            {
                "to": [{"ipBlock": {"cidr": f"{db_address}/32"}}],
                "ports": [{"protocol": "TCP", "port": spec.db.port}],
            }
        )
    return {
        "apiVersion": "networking.k8s.io/v1",
        "kind": "NetworkPolicy",
        "metadata": _meta(settings, spec.key, "policy"),
        "spec": {
            "podSelector": {
                "matchLabels": {shape.LABEL_INSTANCE: settings.instance, shape.LABEL_RUN: spec.key}
            },
            "policyTypes": ["Ingress", "Egress"],
            "ingress": [],
            "egress": egress,
        },
    }


def _locked_down() -> dict[str, Any]:
    return {
        "runAsUser": shape.UID,
        "runAsGroup": shape.UID,
        "runAsNonRoot": True,
        "readOnlyRootFilesystem": True,
        "allowPrivilegeEscalation": False,
        "privileged": False,
        "capabilities": {"drop": ["ALL"]},
        "seccompProfile": {"type": "RuntimeDefault"},
    }


def _memory_dir(volume: str, size: str) -> dict[str, Any]:
    return {"name": volume, "emptyDir": {"medium": "Memory", "sizeLimit": size}}


def policy_check(settings: LauncherSettings, probe: str) -> dict[str, Any]:
    return {
        "name": POLICY,
        "image": settings.sidecar_image,
        "imagePullPolicy": "IfNotPresent",
        "command": ["python3", "-I", "-c", EGRESS_CHECK, probe],
        "securityContext": _locked_down(),
        "resources": {
            "requests": {"cpu": KEEPER_CPU, "memory": KEEPER_MEMORY},
            "limits": {"cpu": KEEPER_CPU, "memory": KEEPER_MEMORY},
        },
    }


def keeper(settings: LauncherSettings, source: str) -> dict[str, Any]:
    return {
        "name": KEEPER,
        "image": settings.sidecar_image,
        "imagePullPolicy": "IfNotPresent",
        "command": ["python3", "-I", "-c", source],
        "securityContext": _locked_down(),
        "resources": {
            "requests": {"cpu": KEEPER_CPU, "memory": KEEPER_MEMORY},
            "limits": {"cpu": KEEPER_CPU, "memory": KEEPER_MEMORY},
        },
        "volumeMounts": [{"name": "out", "mountPath": KEEPER_OUT, "readOnly": True}],
    }


def tool(settings: LauncherSettings, spec: RunSpec) -> dict[str, Any]:
    cpu, memory = f"{int(spec.limits.cpus * 1000)}m", f"{spec.limits.memory_mib}Mi"
    container: dict[str, Any] = {
        "name": TOOL,
        "image": shape.image_ref(settings, spec),
        "imagePullPolicy": "IfNotPresent",
        "securityContext": _locked_down(),
        "resources": {"requests": {"cpu": cpu, "memory": memory}, "limits": {"cpu": cpu, "memory": memory}},
        "volumeMounts": [
            {"name": "in", "mountPath": IN_DIR, "readOnly": True},
            {"name": "out", "mountPath": OUT_DIR},
            {"name": "tmp", "mountPath": "/tmp"},  # noqa: S108
            {"name": "models", "mountPath": shape.models_dir(spec), "readOnly": True},
            {"name": "shm", "mountPath": "/dev/shm"},  # noqa: S108 - a capped, private tmpfs
        ],
        "stdin": False,
        "tty": False,
    }
    if spec.db is not None:
        container["env"] = [
            {"name": DSN_ENV, "valueFrom": {"secretKeyRef": {"name": name(spec.key), "key": "dsn"}}}
        ]
    return container


def job(settings: LauncherSettings, spec: RunSpec, source: str, db_address: str | None) -> dict[str, Any]:
    """The run's Job; ``source`` is the keeper's script (``sandbox_launcher.sidecar``)."""
    if (spec.db is None) != (db_address is None):
        raise ValueError("a run that reads the database needs its address, and only such a run")
    items = [{"key": "request.json", "path": "request.json"}]
    if spec.drp is not None:
        items.append({"key": "drp.json", "path": "drp.json"})
    pod: dict[str, Any] = {
        "runtimeClassName": settings.k8s_runtime_class,
        "restartPolicy": "Never",
        "automountServiceAccountToken": False,
        "enableServiceLinks": False,
        "dnsPolicy": "None",
        "dnsConfig": {"nameservers": ["127.0.0.1"]},  # nothing answers there: a tool has no DNS
        "terminationGracePeriodSeconds": 0,
        "securityContext": {
            "runAsUser": shape.UID,
            "runAsGroup": shape.UID,
            "runAsNonRoot": True,
            "fsGroup": shape.UID,
            "seccompProfile": {"type": "RuntimeDefault"},
        },
        "containers": [keeper(settings, source), tool(settings, spec)],
        "volumes": [
            {
                "name": "in",
                "secret": {"secretName": name(spec.key), "defaultMode": 0o444, "items": items},
            },
            _memory_dir("out", f"{spec.limits.out_mib}Mi"),
            _memory_dir("tmp", f"{settings.tmp_mib}Mi"),
            _memory_dir("models", MODELS_STUB),
            _memory_dir("shm", SHM),
        ],
    }
    if settings.k8s_egress_probe:
        pod["initContainers"] = [policy_check(settings, settings.k8s_egress_probe)]
    if db_address is not None:
        pod["hostAliases"] = [{"ip": db_address, "hostnames": [shape.DB_ALIAS]}]
    if settings.k8s_node_selector:
        pod["nodeSelector"] = dict(settings.k8s_node_selector)
    if settings.k8s_tolerations:
        pod["tolerations"] = list(settings.k8s_tolerations)
    labels = shape.labels(settings, spec.key, "run")
    return {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": _meta(settings, spec.key, "run"),
        "spec": {
            "backoffLimit": 0,
            "activeDeadlineSeconds": spec.limits.timeout_s + settings.keep_s + DEADLINE_SLACK_S,
            "ttlSecondsAfterFinished": 60,
            "template": {"metadata": {"labels": labels}, "spec": pod},
        },
    }

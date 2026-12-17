"""The sandbox's shape (SPEC §7.5, plan D5, ADR-0086) as Docker Engine API bodies. Pure functions: the tests read
them field by field.

A run is two containers, a network and two volumes, all labelled with the launcher instance and the run:

- ``dcs-run-<key>-in`` and ``-out``: tmpfs volumes, size-capped (``out`` at the request's ``out_mib``), owned by uid
  10001. The tool sees ``/dcs/in`` read-only and ``/dcs/out`` writable. Every mount is ``NoCopy``: Docker would
  otherwise copy an image's ``/dcs/out`` (its files, owner and mode) into the empty volume, so an image could fill
  it before the tool runs, and the tool base image's root-owned directory would leave it unwritable.
- ``dcs-run-<key>-side``, the sidecar: holds both volumes for the run's whole life (``/dcs/in`` is written through it
  before the tool starts, ``/dcs/out`` read through it after the tool ends), and, when the run reads the tenant
  database, relays one TCP port to that one database. It runs the launcher's own stdlib script.
- ``dcs-run-<key>``: an internal network (no gateway, no route out) whose only members are the tool and the sidecar,
  answering as ``db``: an ``/etc/hosts`` entry with the sidecar's address on it, never Docker's DNS, which gVisor's
  network stack does not reach (ADR-0113). A run without database access has no network at all.
- ``dcs-run-<key>-tool``: the tool's image by digest with its own entrypoint, as uid 10001, read-only root, no
  capabilities, no privilege gain, CPU, memory (no swap), PID and open-file caps, a small ``/tmp``, its own model
  directory ``/dcs/models/<tool id>/<version>`` read-only (an empty stub: the engine team's store fills it), a
  private IPC namespace with a small ``/dev/shm``, one environment variable (the DSN, when the run reads the
  database), and the runtime this host names (``runsc`` for gVisor).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Final
from urllib.parse import quote

from dcs_contracts.tool_run_request import DSN_ENV, IN_DIR, MODELS_DIR, OUT_DIR
from sandbox_launcher.settings import LauncherSettings
from sandbox_launcher.spec import RunSpec

UID: Final = 10001
DB_ALIAS: Final = "db"
DB_PORT: Final = 5432  # where the sidecar listens on the run's network
SIDECAR_IN: Final = "/run/dcs/in"
SIDECAR_OUT: Final = "/run/dcs/out"
SHM_BYTES: Final = 16 * 1024 * 1024
OPEN_FILES: Final = 1024
SIDECAR_MEMORY: Final = 64 * 1024 * 1024
SIDECAR_PIDS: Final = 32
LOG_CONFIG: Final = {"Type": "json-file", "Config": {"max-size": "1m", "max-file": "1"}}
MIB: Final = 1024 * 1024
MODELS_STUB_BYTES: Final = 64 * 1024
LABEL_INSTANCE: Final = "dcs.launcher"
LABEL_RUN: Final = "dcs.run"
LABEL_ROLE: Final = "dcs.role"


@dataclass(frozen=True)
class Names:
    key: str

    @property
    def network(self) -> str:
        return f"dcs-run-{self.key}"

    @property
    def volume_in(self) -> str:
        return f"dcs-run-{self.key}-in"

    @property
    def volume_out(self) -> str:
        return f"dcs-run-{self.key}-out"

    @property
    def sidecar(self) -> str:
        return f"dcs-run-{self.key}-side"

    @property
    def tool(self) -> str:
        return f"dcs-run-{self.key}-tool"


def labels(settings: LauncherSettings, key: str, role: str) -> dict[str, str]:
    return {LABEL_INSTANCE: settings.instance, LABEL_RUN: key, LABEL_ROLE: role}


def image_ref(settings: LauncherSettings, spec: RunSpec) -> str:
    return f"{settings.registry}/{spec.image.repository}@{spec.image.digest}"


def volume(
    settings: LauncherSettings, key: str, name: str, size_mib: int, *, writable_by_tool: bool
) -> dict[str, Any]:
    mode = "0700" if writable_by_tool else "0755"
    return {
        "Name": name,
        "Driver": "local",
        "DriverOpts": {
            "type": "tmpfs",
            "device": "tmpfs",
            "o": f"size={size_mib}m,uid={UID},gid={UID},mode={mode},nosuid,nodev,noexec",
        },
        "Labels": labels(settings, key, "volume"),
    }


def network(settings: LauncherSettings, key: str) -> dict[str, Any]:
    return {
        "Name": Names(key).network,
        "Driver": "bridge",
        "Internal": True,  # no gateway: nothing on it reaches beyond it
        "Attachable": False,
        "EnableIPv6": False,
        "Labels": labels(settings, key, "network"),
    }


def _mount(source: str, target: str, *, read_only: bool) -> dict[str, Any]:
    return {
        "Type": "volume",
        "Source": source,
        "Target": target,
        "ReadOnly": read_only,
        "VolumeOptions": {"NoCopy": True},  # nothing of the image's reaches the volume
    }


def _locked_down(memory: int, pids: int) -> dict[str, Any]:
    return {
        "ReadonlyRootfs": True,
        "CapDrop": ["ALL"],
        "SecurityOpt": ["no-new-privileges:true"],
        "Privileged": False,
        "Memory": memory,
        "MemorySwap": memory,  # no swap
        "PidsLimit": pids,
        "Ulimits": [{"Name": "nofile", "Soft": OPEN_FILES, "Hard": OPEN_FILES}],
        "IpcMode": "private",
        "ShmSize": SHM_BYTES,
        "LogConfig": LOG_CONFIG,
        "PublishAllPorts": False,
        "RestartPolicy": {"Name": "no"},
        "AutoRemove": False,
    }


def sidecar(settings: LauncherSettings, spec: RunSpec, source: str) -> dict[str, Any]:
    """The sidecar's create body; ``source`` is the relay script (``sandbox_launcher.sidecar``)."""
    names = Names(spec.key)
    target = f"{spec.db.host}:{spec.db.port}" if spec.db else ""
    host = _locked_down(SIDECAR_MEMORY, SIDECAR_PIDS) | {
        "NanoCpus": 250_000_000,
        "Mounts": [
            _mount(names.volume_in, SIDECAR_IN, read_only=False),
            _mount(names.volume_out, SIDECAR_OUT, read_only=True),
        ],
        "Tmpfs": {},
        "NetworkMode": names.network if spec.db else "none",
    }
    body: dict[str, Any] = {
        "Image": settings.sidecar_image,
        "Entrypoint": ["python3", "-I", "-c", source],
        "Cmd": [target, str(DB_PORT)] if target else [],
        "User": f"{UID}:{UID}",
        "Env": [],
        "Labels": labels(settings, spec.key, "sidecar"),
        "NetworkDisabled": spec.db is None,
        "HostConfig": host,
    }
    if spec.db:
        body["NetworkingConfig"] = {"EndpointsConfig": {names.network: {"Aliases": [DB_ALIAS]}}}
    return body


def dsn(spec: RunSpec) -> str:
    """What the tool connects to: the sidecar on the run's network, with the run's own login."""
    assert spec.db is not None  # noqa: S101 - only called for runs that read the database
    password = quote(spec.db.password.get_secret_value(), safe="")
    return f"postgresql://{quote(spec.db.user, safe='')}:{password}@{DB_ALIAS}:{DB_PORT}/{spec.db.dbname}"


def models_dir(spec: RunSpec) -> str:
    """The tool's own model directory (§7.5); the request's tool ID and version are path-safe (their patterns)."""
    return f"{MODELS_DIR}/{spec.request['tool']['id']}/{spec.request['tool']['version']}"


def sidecar_address(inspected: dict[str, Any], key: str) -> str | None:
    """The sidecar's address on the run's network, from its inspection; None when it has none."""
    networks = (inspected.get("NetworkSettings") or {}).get("Networks") or {}
    address = (networks.get(Names(key).network) or {}).get("IPAddress")
    return address if isinstance(address, str) and address else None


def tool(settings: LauncherSettings, spec: RunSpec, db_address: str | None = None) -> dict[str, Any]:
    """The tool's create body; ``db_address`` (the sidecar's on the run's network) when the run reads the database."""
    if (spec.db is None) != (db_address is None):
        raise ValueError("a run that reads the database needs the sidecar's address, and only such a run")
    names = Names(spec.key)
    memory = spec.limits.memory_mib * MIB
    host = _locked_down(memory, settings.pids) | {
        "NanoCpus": int(spec.limits.cpus * 1_000_000_000),
        "Mounts": [
            _mount(names.volume_in, IN_DIR, read_only=True),
            _mount(names.volume_out, OUT_DIR, read_only=False),
            {  # the model store's stub: present, empty, read-only
                "Type": "tmpfs",
                "Target": models_dir(spec),
                "ReadOnly": True,
                "TmpfsOptions": {"SizeBytes": MODELS_STUB_BYTES, "Mode": 0o555},
            },
        ],
        "Tmpfs": {"/tmp": f"rw,nosuid,nodev,noexec,size={settings.tmp_mib}m,mode=1777"},  # noqa: S108
        "NetworkMode": names.network if spec.db else "none",
    }
    if db_address is not None:
        host["ExtraHosts"] = [f"{DB_ALIAS}:{db_address}"]
    if settings.runtime == "runsc":
        host["Runtime"] = "runsc"
    return {
        "Image": image_ref(settings, spec),
        "User": f"{UID}:{UID}",
        "Env": [f"{DSN_ENV}={dsn(spec)}"] if spec.db else [],
        "Labels": labels(settings, spec.key, "tool"),
        "Hostname": "tool",
        "NetworkDisabled": spec.db is None,
        "AttachStdin": False,
        "OpenStdin": False,
        "Tty": False,
        "StopSignal": "SIGKILL",
        "HostConfig": host,
    }

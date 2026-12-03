"""What the sandbox can and cannot do, checked from inside (P1-T3b acceptance: "parsers run without network and as
non-root", verified by test). parse-worker asks for this before its first job and refuses a sandbox that is not
isolated, so a misconfigured deployment fails closed. ``python -m parse_sandbox.selfcheck`` prints it as JSON.
"""

from __future__ import annotations

import contextlib
import json
import os
import socket
import sys
from pathlib import Path
from typing import Any

PROBE_ADDRESSES = (("1.1.1.1", 53), ("8.8.8.8", 443))
PROBE_HOST = "dns.google"


def _proc_status() -> dict[str, str]:
    try:
        lines = Path("/proc/self/status").read_text().splitlines()
    except OSError:
        return {}
    return {k: v.strip() for k, _, v in (line.partition(":") for line in lines)}


def _can_connect() -> bool:
    for address in PROBE_ADDRESSES:
        try:
            with socket.create_connection(address, timeout=2):
                return True
        except OSError:
            continue
    return False


def _can_resolve() -> bool:
    try:
        return bool(socket.getaddrinfo(PROBE_HOST, 443))
    except OSError:
        return False


def _can_write(directory: Path) -> bool:
    probe = directory / f".dcs-selfcheck-{os.getpid()}"
    try:
        fd = os.open(probe, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except OSError:
        return False
    os.close(fd)
    with contextlib.suppress(OSError):
        probe.unlink()
    return True


def _address_space_limit() -> int | None:
    if sys.platform == "linux":
        import resource

        soft, _ = resource.getrlimit(resource.RLIMIT_AS)
        return None if soft == resource.RLIM_INFINITY else soft
    else:
        return None


def facts(scratch: Path | None = None) -> dict[str, Any]:
    status = _proc_status()
    net = Path("/sys/class/net")
    out: dict[str, Any] = {
        "platform": sys.platform,
        "uid": os.getuid() if hasattr(os, "getuid") else None,
        "gid": os.getgid() if hasattr(os, "getgid") else None,
        "cap_eff": int(status["CapEff"], 16) if "CapEff" in status else None,
        "no_new_privs": status.get("NoNewPrivs") == "1" if status else None,
        "interfaces": sorted(os.listdir(net)) if net.is_dir() else None,
        "outbound": _can_connect(),
        "dns": _can_resolve(),
        "root_writable": _can_write(Path("/")),
        "scratch_writable": _can_write(scratch) if scratch is not None else None,
        "address_space_limit": _address_space_limit(),
    }
    out["isolated"] = isolated(out)
    return out


def isolated(f: dict[str, Any]) -> bool:
    """Non-root, no capabilities, no privilege gain, loopback only, nothing reachable, read-only root."""
    return (
        f.get("uid") not in (None, 0)
        and f.get("cap_eff") == 0
        and f.get("no_new_privs") is True
        and f.get("interfaces") == ["lo"]
        and f.get("outbound") is False
        and f.get("dns") is False
        and f.get("root_writable") is False
        and f.get("scratch_writable") is not False
    )


def main() -> None:
    from parse_sandbox.settings import SandboxSettings

    print(json.dumps(facts(Path(SandboxSettings().scratch)), sort_keys=True))


if __name__ == "__main__":
    main()

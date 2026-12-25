"""The SSH server a database source is reached through (P5-T2b, ADR-0175): what its owner says of it, and what DCS says
back.

``source.config["ssh"]``, absent where DCS connects directly: ``{"host", "port", "user", "host_key", "key_pair"}``.

* ``host_key``: the server's own, as one OpenSSH line, once the owner has confirmed it; the acquire worker signs in to
  no server that shows another. A server on another host or port has another, so it goes when either changes.
* ``key_pair``: DCS's own for this source, made by the acquire worker (ADR-0174): the public half and when it was
  stored. The owner adds it to the server's ``authorized_keys`` with what it may do written before it: open a way to
  their database, and run nothing.

Pure: no I/O. A key's public half and its fingerprint are no secrets; a host and a user are the owner's, and are in no
log line and no audit entry.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import datetime
from typing import Any, Final

from control_api.schemas import DatabaseSshIn, DatabaseSshOut, SshHostKeyOut
from control_api.sftp import parse_public_key
from dcs_contracts.connector_spec import ConnectorSpec, takes_ssh

# A name or an address, and nothing that ends a quoted option in ``authorized_keys``.
_PLAIN_HOST: Final = re.compile(r"[A-Za-z0-9._:-]{1,253}")
# The port of a connector whose settings may name none (its class's ``DEFAULT_PORT``).
USUAL_PORTS: Final[Mapping[str, int]] = {"mongodb": 27017}


def problems(spec: ConnectorSpec, given: DatabaseSshIn | None) -> list[str]:
    """What is wrong with the server given."""
    if given is None or given.mode == "direct":
        return []
    if not takes_ssh(spec):
        return ["/ssh: DCS does not reach this kind of database through an SSH server"]
    if given.host_key is None:
        return []
    try:
        parse_public_key(given.host_key)
    except ValueError as exc:
        return [f"/ssh/host_key: {exc}"]
    return []


def unnamed(spec: ConnectorSpec, settings: Mapping[str, Any]) -> list[str]:
    """The settings that must name a database behind an SSH server, and do not."""
    return [
        f"/settings/{name}: a server's name or address, as the SSH server knows it"
        for name in spec.get("hosts", [])
        if not _PLAIN_HOST.fullmatch(str(settings.get(name) or ""))
    ]


def config_of(given: DatabaseSshIn, before: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """``config["ssh"]`` as the owner now has it; None: DCS connects directly. A host key confirmed for the same server
    stays, and so does DCS's key pair."""
    if given.mode == "direct":
        return None
    kept = dict(before or {})
    out: dict[str, Any] = {"host": given.host, "port": given.port, "user": given.user}
    if given.host_key is not None:
        out["host_key"] = parse_public_key(given.host_key).public_key
    elif "host_key" in kept and not moved(kept, out):
        out["host_key"] = kept["host_key"]
    if "key_pair" in kept:
        out["key_pair"] = kept["key_pair"]
    return out


def moved(before: Mapping[str, Any] | None, after: Mapping[str, Any] | None) -> bool:
    """Whether DCS goes through another server than before, or through one where it went directly: the database behind
    it may be another too."""

    def server(ssh: Mapping[str, Any] | None) -> tuple[str, int] | None:
        return None if ssh is None else (str(ssh["host"]).rstrip(".").lower(), int(ssh["port"]))

    return server(before) != server(after)


def through(ssh: Mapping[str, Any] | None) -> str | None:
    """The server a credential typed now goes through (``connector_spec.credential_hosts``)."""
    return None if ssh is None else str(ssh["host"])


def host_key_out(line: str) -> SshHostKeyOut:
    """A host key as its owner compares it: ``ssh-keygen -l`` prints the same fingerprint on the server."""
    parsed = parse_public_key(line)
    return SshHostKeyOut(algorithm=parsed.algorithm, fingerprint=parsed.fingerprint, key=parsed.public_key)


def authorized_key(connector: str, settings: Mapping[str, Any], public_key: str) -> str | None:
    """The line for the server's ``authorized_keys``: DCS's key opens a way to the database, and neither a shell nor any
    command (``restrict`` alone would let it run one). None where the settings name no database such a line can hold."""
    host, port = str(settings.get("host") or ""), settings.get("port") or USUAL_PORTS.get(connector)
    if not _PLAIN_HOST.fullmatch(host) or not isinstance(port, int):
        return None
    to = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
    return f'restrict,port-forwarding,permitopen="{to}",command="exit 1" {public_key} dcs'


def view(connector: str, config: Mapping[str, Any], public_key: str | None) -> DatabaseSshOut | None:
    """What S-08 shows. ``public_key``: the half of the pair DCS holds now."""
    ssh = config.get("ssh")
    if ssh is None:
        return None
    line = ssh.get("host_key")
    return DatabaseSshOut(
        host=ssh["host"],
        port=ssh["port"],
        user=ssh["user"],
        host_key=host_key_out(line) if line else None,
        public_key=public_key,
        authorized_key=authorized_key(connector, config.get("settings") or {}, public_key)
        if public_key
        else None,
    )


def with_pair(ssh: Mapping[str, Any], public_key: str, stored_at: str) -> dict[str, Any]:
    """``ssh`` with DCS's pair, unless a newer one's half is there already."""
    before = (ssh.get("key_pair") or {}).get("stored_at")
    if before is not None and datetime.fromisoformat(before) > datetime.fromisoformat(stored_at):
        return dict(ssh)
    return {**ssh, "key_pair": {"public_key": public_key, "stored_at": stored_at}}

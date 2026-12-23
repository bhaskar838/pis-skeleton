"""A connector against its vendor's real API, for the nightly live job (P4-T11, ADR-0149; SPEC §14.2).

CI never calls a vendor; this does, once a night, for each connector whose account exists: the job passes the account
as ``DCS_LIVE_CONFIG`` (a repository secret holding ``{"auth_type", "settings", "credentials"}``) and runs

    python -m dcs_connector_sdk.live <connector>

which checks the sign-in, then reads each default stream's first page (a drive: each pick's version), and prints what
it found as counts, never a value or a credential. Nothing is kept. A connector without an account is skipped.
Exit 0 when everything answered as the contract expects, 1 otherwise (2 for a config that cannot be read).
"""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Callable, Mapping
from importlib.metadata import entry_points
from typing import TextIO

from dcs_connector_sdk.drive import DriveConnector
from dcs_connector_sdk.rest import ConnectorError, RestConnector
from dcs_connector_sdk.types import RecordBatch, ResolvedConfig, StreamSelection

ENV = "DCS_LIVE_CONFIG"


def connector_class(name: str) -> type[RestConnector] | None:
    for ep in entry_points(group="dcs.connectors"):
        if ep.name == name:
            loaded: type[RestConnector] = ep.load()
            return loaded
    return None


def config_from(raw: str) -> ResolvedConfig:
    doc = json.loads(raw)
    if not isinstance(doc, Mapping):
        raise ValueError("the live config is a JSON object")
    auth, settings, credentials = doc.get("auth_type"), doc.get("settings", {}), doc.get("credentials", {})
    if not isinstance(auth, str) or not isinstance(settings, Mapping) or not isinstance(credentials, Mapping):
        raise ValueError("the live config names auth_type, settings and credentials")
    if not all(isinstance(v, str) for v in credentials.values()):
        raise ValueError("credentials are text")
    return ResolvedConfig(dict(settings), auth, {str(k): str(v) for k, v in credentials.items()})


def first_page(connector: RestConnector, cfg: ResolvedConfig, stream: str) -> int:
    """The records of the stream's first page; the read stops there."""
    for event in connector.read(cfg, [StreamSelection(stream)], {}):
        if isinstance(event, RecordBatch) and event.stream == stream:
            return len(event.records)
    return 0


def check_live(cls: type[RestConnector], cfg: ResolvedConfig, out: TextIO) -> bool:
    connector = cls()
    result = connector.check(cfg)
    out.write(f"check: {'ok' if result.ok else result.reason}\n")
    if not result.ok:
        return False
    ok = True
    if isinstance(connector, DriveConnector):
        for n, pick in enumerate(connector.picks(cfg), 1):
            try:
                found = connector.stat(cfg, pick)
                out.write(f"pick {n}: a version{' and a size' if found.size is not None else ''}\n")
            except ConnectorError as exc:
                out.write(f"pick {n}: {exc.reason}\n")
                ok = False
        return ok
    for stream in (s for s in connector.spec()["streams"] if s["default"]):
        try:
            out.write(
                f"{stream['name']}: {first_page(connector, cfg, stream['name'])} records on the first page\n"
            )
        except ConnectorError as exc:
            out.write(f"{stream['name']}: {exc.reason}\n")
            ok = False
    return ok


def main(
    argv: list[str] | None = None,
    env: Mapping[str, str] | None = None,
    out: TextIO | None = None,
    find: Callable[[str], type[RestConnector] | None] = connector_class,
) -> int:
    args = sys.argv[1:] if argv is None else argv
    environ = os.environ if env is None else env
    stream = out or sys.stdout
    if len(args) != 1:
        stream.write("usage: python -m dcs_connector_sdk.live <connector>\n")
        return 2
    cls = find(args[0])
    if cls is None:
        stream.write(f"{args[0]}: no such connector\n")
        return 2
    raw = environ.get(ENV, "")
    if not raw:
        stream.write(f"{args[0]}: no live account; skipped\n")
        return 0
    try:
        cfg = config_from(raw)
    except (ValueError, json.JSONDecodeError):
        stream.write(f"{args[0]}: the live config cannot be read\n")  # never echo it: it holds credentials
        return 2
    return 0 if check_live(cls, cfg, stream) else 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())

"""The connector contract suite (SPEC §14.4, P4-T11, ADR-0149): every connector, the same cases, from its spec.

Each connector's tests call ``run`` once with the config its cassettes were written for; nothing here calls a vendor.
The cases, generated from ``spec()``:

* ``spec``: the spec keeps to Connector Spec v1 and names the connector's streams.
* ``check``: the check passes on its cassette (``check.json``), and an account that refuses every request (401) fails
  it with a reason code, never an exception.
* ``discover``: the same streams, the spec's, every time.
* ``read`` (each stream, from ``<stream>.json`` alone): it reads to the last page (every interaction of its cassette
  played), each record holds the stream's primary key, and its checkpoints never move the cursor back.
* ``retry_429`` and ``retry_5xx``: the first request answered 429 (``Retry-After: 0``) or 503, the read is tried again
  and reads the same records.
* ``unauthorized``: a read the vendor refuses with 401 fails with ``unauthorized``, which an OAuth source's sync turns
  into a token refresh (ADR-0123).
* ``manifest``: the streams' Bronze and a batch manifest of them keep to the Ingestion Manifest contract.

And three for security (P4-T12, ADR-0150):

* ``hostile_hosts``: each text setting, and the account address a sign-in answers (``BASE_FROM``), set to a hostile
  address (loopback, the cloud metadata address, private ranges, ``file://``, an IPv4 in hex or decimal, ``user@``
  tricks): the connector's address either refuses it or stays an https address at a host that is no IP literal of
  those ranges. A name that resolves to one is the egress guard's to refuse (``acquire_worker.egress``).
* ``no_secret_logged``: nothing logged at production levels while the suite runs holds a credential's value.
* ``webhooks``: for a connector that takes them, a body signed with another secret, a body changed after signing and
  a missing signature never verify.

A drive (``dcs_connector_sdk.drive``) reads no records: its read cases are each pick's ``stat`` and ``download`` from
``files.json``, and it has no manifest of its own (the file pipeline writes one per file).

Findings name a case, a stream and what broke, never a record's value.
"""

from __future__ import annotations

import contextlib
import itertools
import logging
import tempfile
import uuid
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any, get_args
from urllib.parse import urlsplit

import requests
from requests.adapters import BaseAdapter

from dcs_connector_sdk.addresses import private_literal
from dcs_connector_sdk.bronze import BronzeWriter
from dcs_connector_sdk.cassette import Cassette, load
from dcs_connector_sdk.drive import DriveConnector, is_drive
from dcs_connector_sdk.manifest import StoredTable, api_manifest
from dcs_connector_sdk.rest import ConnectorError, RestConnector, default_session
from dcs_connector_sdk.state import StreamState
from dcs_connector_sdk.testing import replay_session
from dcs_connector_sdk.types import CheckReason, RecordBatch, ResolvedConfig, StateCheckpoint, StreamSelection
from dcs_connector_sdk.webhooks import sign, verify
from dcs_contracts.connector_spec import ConnectorSpecError
from dcs_contracts.manifest import ManifestError

REASONS = frozenset(get_args(CheckReason))
CASES = (
    "spec",
    "check",
    "discover",
    "read",
    "retry_429",
    "retry_5xx",
    "unauthorized",
    "manifest",
    "hostile_hosts",
    "no_secret_logged",
    "webhooks",
)
HOSTILE = (
    "http://127.0.0.1",
    "https://127.0.0.1",
    "http://169.254.169.254/latest/meta-data/",
    "https://169.254.169.254",
    "http://[::1]:8080",
    "https://[::ffff:127.0.0.1]",
    "https://10.0.0.5",
    "https://192.168.1.1",
    "https://localhost",
    "file:///etc/passwd",
    "https://cassette@127.0.0.1",
    "https://0x7f000001",
    "https://2130706433",
    "127.0.0.1",
    "169.254.169.254",
)
SECRET_MIN = 6  # shorter credential values (a flag, a region) are not judged
MB = 1 << 20


@dataclass(frozen=True)
class Finding:
    case: str
    stream: str | None
    detail: str


class _Answer(BaseAdapter):
    """Answers every request with one status and an empty JSON object: an account that refuses everything."""

    def __init__(self, status: int) -> None:
        super().__init__()
        self.status = status

    def send(
        self,
        request: requests.PreparedRequest,
        stream: bool = False,
        timeout: float | tuple[float | None, float | None] | None = None,
        verify: bool | str = True,
        cert: str | tuple[str, str] | None = None,
        proxies: dict[str, str] | None = None,
    ) -> requests.Response:
        response = requests.Response()
        response.status_code = self.status
        response._content = b"{}"
        response._content_consumed = True
        response.headers["Content-Type"] = "application/json"
        response.headers["Retry-After"] = "0"
        response.url = request.url or ""
        response.request = request
        return response

    def close(self) -> None:
        return None


class _FirstAnswered(BaseAdapter):
    """The first request answered ``status``, every later one by the adapter it wraps (the cassettes)."""

    def __init__(self, inner: BaseAdapter, status: int) -> None:
        super().__init__()
        self.inner, self.first, self.answered = inner, _Answer(status), False

    def send(
        self,
        request: requests.PreparedRequest,
        stream: bool = False,
        timeout: float | tuple[float | None, float | None] | None = None,
        verify: bool | str = True,
        cert: str | tuple[str, str] | None = None,
        proxies: dict[str, str] | None = None,
    ) -> requests.Response:
        if not self.answered:
            self.answered = True
            return self.first.send(request)
        return self.inner.send(request, stream, timeout, verify, cert, proxies)

    def close(self) -> None:
        self.inner.close()


def _refusing(status: int) -> requests.Session:
    session = default_session(max_attempts=1, backoff=0, max_delay_s=0)
    for prefix in ("https://", "http://"):
        session.mount(prefix, _Answer(status))
    return session


def _flaky(tapes: list[Cassette], status: int) -> requests.Session:
    session, replay = replay_session(*tapes, attempts=3)
    wrapped = _FirstAnswered(replay, status)
    for prefix in ("https://", "http://"):
        session.mount(prefix, wrapped)
    return session


def _value(record: Mapping[str, Any], path: str) -> Any:
    found: Any = record
    for part in path.split("."):
        if not isinstance(found, Mapping) or part not in found:
            return None
        found = found[part]
    return found


@dataclass
class _Read:
    records: list[Mapping[str, Any]]
    pages: list[tuple[int, RecordBatch]]
    states: list[StreamState]


def _read(connector: RestConnector, cfg: ResolvedConfig, stream: str) -> _Read:
    out = _Read([], [], [])
    for event in connector.read(cfg, [StreamSelection(stream)], {}):
        if isinstance(event, RecordBatch) and event.stream == stream:
            out.records.extend(event.records)
            out.pages.append((len(out.pages) + 1, event))
        elif isinstance(event, StateCheckpoint) and event.stream == stream:
            out.states.append(event.state)
    return out


def _backwards(states: list[StreamState]) -> bool:
    cursors = [s.cursor for s in states if s.cursor is not None]
    return any(
        type(before) is type(after) and after < before  # type: ignore[operator]
        for before, after in itertools.pairwise(cursors)
    )


class _Logged(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        with contextlib.suppress(Exception):
            self.messages.append(record.getMessage())


@contextlib.contextmanager
def _captured() -> Iterator[_Logged]:
    """What the process logs at production levels (INFO; dlt's logger kept at WARNING by the SDK) meanwhile."""
    handler, root = _Logged(), logging.getLogger()
    level = root.level
    root.addHandler(handler)
    root.setLevel(logging.INFO)
    try:
        yield handler
    finally:
        root.removeHandler(handler)
        root.setLevel(level)


class _Suite:
    def __init__(self, cls: type[RestConnector], cfg: ResolvedConfig, cassettes: Path, now: datetime) -> None:
        self.cls, self.cfg, self.cassettes, self.now = cls, cfg, cassettes, now
        self.findings: list[Finding] = []

    def connector(self, session: requests.Session) -> RestConnector:
        return self.cls(session, clock=lambda: self.now)

    def note(self, case: str, stream: str | None, detail: str) -> None:
        self.findings.append(Finding(case, stream, detail))

    def tapes(self, name: str) -> list[Cassette] | None:
        path = self.cassettes / f"{name}.json"
        return [load(path)] if path.is_file() else None

    # ------------------------------------------------------------------------------------------------ the cases
    def spec(self) -> list[str] | None:
        try:
            spec = self.cls().spec()
        except (ConnectorSpecError, ValueError) as exc:
            self.note("spec", None, f"the spec does not keep to Connector Spec v1 ({type(exc).__name__})")
            return None
        return [s["name"] for s in spec["streams"]]

    def check(self) -> None:
        tapes = self.tapes("check")
        if tapes is None:
            self.note("check", None, "no check.json cassette")
        else:
            session, _ = replay_session(*tapes, attempts=1)
            result = self.connector(session).check(self.cfg)
            if not result.ok:
                self.note("check", None, f"the check failed on its cassette ({result.reason})")
        try:
            refused = self.connector(_refusing(401)).check(self.cfg)
        except Exception as exc:  # noqa: BLE001 - the case is that nothing escapes
            self.note("check", None, f"a refused check raised {type(exc).__name__}")
            return
        if refused.ok or refused.reason not in REASONS:
            self.note("check", None, f"a refused check answered ok={refused.ok}, reason={refused.reason}")

    def discover(self, names: list[str]) -> None:
        first = [d.name for d in self.cls().discover(self.cfg)]
        second = [d.name for d in self.cls().discover(self.cfg)]
        if first != second or first != names:
            self.note("discover", None, "discover is not the spec's streams, the same every time")

    def read(self, name: str) -> _Read | None:
        tapes = self.tapes(name)
        if tapes is None:
            self.note("read", name, "no cassette for the stream")
            return None
        session, replay = replay_session(*tapes, attempts=1)
        try:
            found = _read(self.connector(session), self.cfg, name)
        except ConnectorError as exc:
            self.note("read", name, f"the read failed ({exc.reason})")
            return None
        except Exception as exc:  # noqa: BLE001 - asked what its cassette lacks, or crashed: a finding, not a stop
            self.note("read", name, f"the read raised {type(exc).__name__}")
            return None
        if replay.unplayed():
            self.note(
                "read", name, f"the read stopped before its last page ({len(replay.unplayed())} not asked)"
            )
        if not found.records:
            self.note("read", name, "the read kept no record")
        spec = {s["name"]: s for s in self.cls().spec()["streams"]}[name]
        missing = sum(1 for r in found.records for key in spec["primary_key"] if _value(r, key) is None)
        if missing:
            self.note("read", name, f"{missing} primary key values missing")
        if _backwards(found.states):
            self.note("read", name, "a checkpoint moved the cursor back")
        self.retries(name, tapes, len(found.records))
        self.unauthorized(name)
        return found

    def retries(self, name: str, tapes: list[Cassette], expected: int) -> None:
        for case, status in (("retry_429", 429), ("retry_5xx", 503)):
            try:
                again = _read(self.connector(_flaky(tapes, status)), self.cfg, name)
            except ConnectorError as exc:
                self.note(case, name, f"a first answer of {status} was not tried again ({exc.reason})")
                continue
            except Exception as exc:  # noqa: BLE001
                self.note(
                    case, name, f"after a first answer of {status} the read raised {type(exc).__name__}"
                )
                continue
            if len(again.records) != expected:
                self.note(
                    case, name, f"after a first answer of {status} the read kept {len(again.records)} records"
                )

    def unauthorized(self, name: str) -> None:
        try:
            _read(self.connector(_refusing(401)), self.cfg, name)
        except ConnectorError as exc:
            if exc.reason != "unauthorized":
                self.note("unauthorized", name, f"a 401 was read as {exc.reason}")
            return
        except Exception as exc:  # noqa: BLE001 - the case is that a refusal is a reason, not a crash
            self.note("unauthorized", name, f"a 401 raised {type(exc).__name__}")
            return
        self.note("unauthorized", name, "a 401 did not fail the read")

    def manifest(self, reads: Mapping[str, _Read]) -> None:
        spec = self.cls().spec()
        with tempfile.TemporaryDirectory(prefix="dcs-contract-") as tmp:
            work = Path(tmp)
            writer = BronzeWriter(work / "spill", parser=f"{self.cls.id}/{self.cls.version}")
            for name, found in reads.items():
                for page, batch in found.pages:
                    writer.add(name, batch.records, page=page, positions=batch.positions)
            (out := work / "out").mkdir()
            prefix = "s3://dcs-contract/tenants/t_contract00/bronze/" + str(uuid.uuid4())
            tables = [
                StoredTable(t, f"{prefix}/{t.dataset}/", (f"{prefix}/_landing/{t.stream}.jsonl.zst",))
                for t in writer.finish(out)
            ]
            states = {n: r.states[-1] for n, r in reads.items() if r.states}
            try:
                api_manifest(
                    batch_id=str(uuid.uuid4()),
                    tenant_id="t_contract00",
                    source_id=str(uuid.uuid4()),
                    spec=spec,
                    extracted_at=self.now,
                    window={"mode": "full", "to": self.now.isoformat()},
                    tables=tables,
                    states=states,
                    producer={"service": "contract-test", "version": "1", "workflow_id": "contract"},
                    consent_record_id=None,
                )
            except (ManifestError, ValueError) as exc:
                self.note(
                    "manifest",
                    None,
                    f"the batch's manifest does not keep to its contract ({type(exc).__name__})",
                )

    def hostile_hosts(self) -> None:
        spec = self.cls().spec()
        settings = [n for n, p in spec["config_schema"]["properties"].items() if p.get("type") == "string"]
        targets = [("settings", n) for n in settings]
        if self.cls.BASE_FROM is not None:
            targets.append(("credentials", self.cls.BASE_FROM))
        for where, name in targets:
            for value in HOSTILE:
                if where == "settings":
                    cfg = replace(self.cfg, settings={**self.cfg.settings, name: value}, base_url=None)
                else:
                    cfg = replace(self.cfg, credentials={**self.cfg.credentials, name: value}, base_url=None)
                try:
                    base = self.cls.base_for(spec, cfg)
                except ConnectorError:
                    continue  # refused: the connector reaches no such address
                except Exception as exc:  # noqa: BLE001
                    self.note(
                        "hostile_hosts", None, f"{where}.{name}: the address raised {type(exc).__name__}"
                    )
                    continue
                parts = urlsplit(base)
                if parts.scheme != "https" or not parts.hostname or private_literal(parts.hostname):
                    self.note(
                        "hostile_hosts", None, f"{where}.{name}: a hostile value became the API's address"
                    )
                    break

    def secrets_logged(self, messages: list[str]) -> None:
        values = [v for v in self.cfg.credentials.values() if len(v) >= SECRET_MIN]
        leaked = sum(1 for m in messages if any(v in m for v in values))
        if leaked:
            self.note("no_secret_logged", None, f"{leaked} log lines hold a credential's value")

    def webhooks(self) -> None:
        hooks = self.cls().spec().get("webhooks")
        if not hooks:
            return
        signature, secret, body = hooks["signature"], b"contract-secret", b'{"event":"x"}'
        header = signature["header"]
        good = {header: sign(signature, secret, body)}
        if not verify(signature, secret, body, good):
            self.note("webhooks", None, "a body signed with the secret does not verify")
        forged: tuple[tuple[str, bytes, dict[str, str]], ...] = (
            ("another secret", body, {header: sign(signature, b"another-secret", body)}),
            ("a changed body", body + b" ", good),
            ("no signature", body, {}),
        )
        for what, sent, headers in forged:
            if verify(signature, secret, sent, headers):
                self.note("webhooks", None, f"a webhook with {what} verifies")

    def drive(self, connector_cls: type[DriveConnector]) -> None:
        tapes = self.tapes("files")
        if tapes is None:
            self.note("read", "files", "no files.json cassette")
            return
        session, _ = replay_session(*tapes, attempts=1)
        drive = connector_cls(session, clock=lambda: self.now)
        for pick in drive.picks(self.cfg):
            try:
                found = drive.stat(self.cfg, pick)
                body = b"".join(drive.download(self.cfg, found, 64 * MB))
            except ConnectorError as exc:
                self.note("read", "files", f"a pick could not be fetched ({exc.reason})")
                continue
            if not found.version or not body:
                self.note("read", "files", "a pick has no version or no bytes")
        first = drive.picks(self.cfg)[:1]
        for pick in first:
            for case, status in (("retry_429", 429), ("retry_5xx", 503)):
                try:
                    connector_cls(_flaky(tapes, status), clock=lambda: self.now).stat(self.cfg, pick)
                except ConnectorError as exc:
                    self.note(case, "files", f"a first answer of {status} was not tried again ({exc.reason})")
            try:
                connector_cls(_refusing(401), clock=lambda: self.now).stat(self.cfg, pick)
                self.note("unauthorized", "files", "a 401 did not fail the stat")
            except ConnectorError as exc:
                if exc.reason != "unauthorized":
                    self.note("unauthorized", "files", f"a 401 was read as {exc.reason}")


def run(cls: type[RestConnector], cfg: ResolvedConfig, cassettes: Path, *, now: datetime) -> list[Finding]:
    """Every case for one connector, with the config its cassettes were written for; ``[]`` when it keeps them."""
    suite = _Suite(cls, cfg, cassettes, now)
    names = suite.spec()
    if names is None:
        return suite.findings
    with _captured() as logged:
        suite.check()
        suite.discover(names)
        if is_drive(cls):
            assert issubclass(cls, DriveConnector)  # noqa: S101 - is_drive
            suite.drive(cls)
        else:
            reads = {name: found for name in names if (found := suite.read(name)) is not None}
            if reads:
                suite.manifest(reads)
    suite.secrets_logged(logged.messages)
    suite.hostile_hosts()
    suite.webhooks()
    return suite.findings


__all__ = ["CASES", "Finding", "run"]

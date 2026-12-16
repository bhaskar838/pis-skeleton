"""The contract test on import, the tool runner's side (P3-T2b2, ADR-0111; ADR-0109): each case of
``dcs_contracts.contract_test`` run in the sandbox, as the suite runs it on a developer's machine, and judged there.

``cases`` reads the version and checks its manifest against the contract, the CBM this release carries and ERI 1.0
(the import checked it already; the report says so again). When it holds, the runs are ``run_cases``: one per fixture
with the default params, and the ``params`` case when the schema allows one.

``case`` runs one: a run ID of its own, the version's image by digest under the panel's caps (a manifest above them
breaks the contract: this deployment could never run it), the fixture's DRP, and, when the manifest reads views, a run
login in the fixture's database (``contract.fixtures`` named it; ``credentials.RunLogins`` makes it as for any
run). The launcher's events give the protocol lines, the exit code and how many other lines stdout had; ``/dcs/out``
gives the result and every file. ``judge`` decides. Whatever happens, the sandbox is removed and then the login.

Nothing is written to a tenant or counted as an organisation's sandbox time, and nothing the tool printed is logged.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import tempfile
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Final, cast

from sqlalchemy import select
from temporalio import activity

from control_api.config import ConfigRegistry
from control_api.db import Database
from control_api.models import ToolVersion
from control_api.settings import ControlSettings
from control_api.tool_registry import cbm_names
from dcs_contracts.contract_test import (
    FIXTURES,
    CaseReport,
    RunCase,
    RunOutcome,
    check_manifest,
    judge,
    run_cases,
    skipped,
)
from dcs_contracts.tool_fixture import load_fixture
from dcs_contracts.tool_run_request import DSN_ENV, ENGINE_SCHEMA, ERI_VERSION, parse_line
from dcs_contracts.workflows import (
    CONTRACT_CASE_ACTIVITY,
    CONTRACT_CASES_ACTIVITY,
    ContractCaseInput,
    ContractTestInput,
)
from tool_runner import outputs, plan
from tool_runner.activities import (
    CAPS,
    LOGIN_GRACE,
    MIB,
    SPOOL_BYTES,
    START_MARGIN_S,
    Version,
    heartbeats,
    refused,
)
from tool_runner.credentials import RunLogin, RunLogins
from tool_runner.launcher import Launcher, LauncherBusy, LauncherError, LauncherRefused

log = logging.getLogger(__name__)

TRIGGER: Final = {"type": "contract_test", "by": None}
COUNTRY: Final = "IN"  # the fixtures' (Northwind Fitness keeps its books in INR)


def _now() -> datetime:
    return datetime.now(UTC)


def drp_version(drp: dict[str, Any]) -> str:
    """The request's ``drp_snapshot_version`` for a fixture's DRP: stable for the same document."""
    return "drp_" + hashlib.sha256(json.dumps(drp, sort_keys=True).encode()).hexdigest()[:32]


def _broken(case: RunCase, errors: list[str]) -> CaseReport:
    return {
        "case": case["name"],
        "passed": False,
        "outcome": "broken",
        "errors": errors,
        "notes": [],
        "seconds": None,
    }


@dataclass
class ContractActivities:
    settings: ControlSettings
    db: Database  # the Control DB as dcs_control_tools: every scope reads the registry
    config: ConfigRegistry
    logins: RunLogins
    launcher: Launcher
    clock: Callable[[], datetime] = field(default=_now)

    def all(self) -> list[Callable[..., Any]]:
        return [self.cases, self.case]

    async def version(self, tool_id: str, version: str) -> Version:
        async with self.db.platform_tx() as s:
            row = (
                await s.execute(
                    select(
                        ToolVersion.repository,
                        ToolVersion.image_digest,
                        ToolVersion.manifest,
                        ToolVersion.status,
                    ).where(ToolVersion.tool_id == tool_id, ToolVersion.version == version)
                )
            ).one_or_none()
        if row is None:
            raise refused("no such tool version")
        return Version(row.repository, row.image_digest, dict(row.manifest), row.status)

    @activity.defn(name=CONTRACT_CASES_ACTIVITY)
    async def cases(self, inp: ContractTestInput) -> dict[str, Any]:
        """``manifest``: its case report; ``runs``: the cases to run; ``skipped``: what is not run, and why;
        ``timeout_s``: each run's timeout (the manifest's)."""
        found = await self.version(inp.tool_id, inp.version)
        entities, views = cbm_names()
        checked = check_manifest(found.manifest, entities=entities, views=views)
        if not checked["passed"]:
            why = "the manifest breaks its contract"
            return {
                "manifest": checked,
                "runs": [],
                "skipped": [skipped(f, why) for f in FIXTURES],
                "timeout_s": 0,
            }
        timeout = int(found.manifest["compute"]["timeout_s"])
        return {"manifest": checked, "runs": run_cases(found.manifest), "skipped": [], "timeout_s": timeout}

    @activity.defn(name=CONTRACT_CASE_ACTIVITY)
    async def case(self, inp: ContractCaseInput) -> CaseReport:
        case = cast(RunCase, inp.case)
        found = await self.version(inp.tool_id, inp.version)
        manifest = found.manifest
        caps = plan.Caps(**{name: await self.config.get_int(key) for name, key in CAPS.items()})
        try:
            limits = plan.limits(manifest.get("compute", {}), caps)
        except plan.Refused as e:
            return _broken(case, [f"/compute: more than this deployment's Engine bay allows ({e.failure})"])
        fixture = load_fixture(case["fixture"])
        drp = fixture["drp"]
        run_id = f"run_{uuid.uuid4().hex}"
        deadline = self.clock() + timedelta(seconds=limits.timeout_s + START_MARGIN_S)
        request = {
            "eri_version": ERI_VERSION,
            "run_id": run_id,
            "tenant_id": inp.tenant_id,
            "tool": {"id": inp.tool_id, "version": inp.version},
            "params": case["params"],
            "drp_snapshot_version": drp_version(drp),
            "db": {"dsn_env": DSN_ENV, "schema": ENGINE_SCHEMA},
            "locale": plan.locale(COUNTRY, {}),
            "trigger": TRIGGER,
            "deadline": plan.deadline(deadline),
        }
        login = None
        if manifest.get("reads"):
            login = await self.logins.grant(inp.tenant_id, run_id, valid_until=deadline + LOGIN_GRACE)
        spec = {
            "run_id": run_id,
            "image": {"repository": found.repository, "digest": found.image_digest},
            "limits": limits.spec(),
            "request": request,
            "drp": drp,
            "db": self._db(login),
        }
        async with heartbeats():
            outcome = await self._sandbox(run_id, inp.tenant_id, spec, limits, login)
        if isinstance(outcome, list):  # the launcher's rules: this image can never run here as it is
            return _broken(case, ["the sandbox launcher refused the run: " + "; ".join(outcome[:5])])
        found_report = judge(case, manifest, run_id, outcome)
        log.info(
            "contract case judged",
            extra={
                "tool_id": inp.tool_id,
                "version": inp.version,
                "case": case["name"],
                "outcome": found_report["outcome"],
                "verdict": "passed" if found_report["passed"] else "failed",  # "passed" would be redacted
            },
        )
        return found_report

    def _db(self, login: RunLogin | None) -> dict[str, Any] | None:
        if login is None:
            return None
        return {
            "host": self.settings.tenant_db_host,
            "port": self.settings.tenant_db_port,
            "dbname": login.dbname,
            "user": login.user,
            "password": login.password,
        }

    async def _sandbox(
        self, run_id: str, tenant_id: str, spec: dict[str, Any], limits: plan.Limits, login: RunLogin | None
    ) -> RunOutcome | list[str]:
        """The run's outcome, or the launcher's problems with the spec (``path: rule``, no values) when it refused
        it; whatever happens, removes the sandbox and then the login. A launcher that failed or was busy raises
        ``LauncherError``, which the activity's retry meets with a new run."""
        placed = False
        try:
            lines: list[Any] = []
            last: dict[str, Any] | None = None
            events = self.launcher.events(spec, read_timeout_s=float(limits.timeout_s + START_MARGIN_S))
            try:
                async with contextlib.aclosing(events):
                    async for event in events:
                        placed = True
                        kind = event.get("event")
                        if kind in ("exit", "error"):
                            last = event
                            break
                        if kind == "line" and isinstance(event.get("line"), dict):
                            checked = parse_line(json.dumps(event["line"], separators=(",", ":")))
                            if checked is not None:
                                lines.append(checked)
            except LauncherBusy as e:
                placed = e.status == 409
                raise
            except LauncherRefused as e:
                return list(e.problems)
            if last is None or last.get("event") != "exit":
                raise LauncherError("the run ended without its exit")
            with tempfile.SpooledTemporaryFile(max_size=SPOOL_BYTES) as tar:
                await self.launcher.out(run_id, tar, max_bytes=limits.out_mib * MIB + outputs.TAR_SLACK)
                try:
                    out = outputs.read_out(tar)
                except outputs.Unreadable:
                    out = outputs.Out()
            result: Any = None
            unreadable = False
            if out.result is not None:
                try:
                    result = json.loads(out.result)
                except ValueError:
                    unreadable = True
            timed_out = bool(last.get("timed_out"))
            code = last.get("code")
            return {
                "code": None if timed_out or not isinstance(code, int) else code,
                "timed_out": timed_out,
                "seconds": float(last.get("seconds") or 0.0),
                "lines": lines,
                "stray": int(last.get("rejected_lines") or 0),
                "result": result,
                "unreadable": unreadable,
                "files": out.names,
            }
        finally:
            if placed:
                try:
                    await self.launcher.remove(run_id)
                except LauncherError:  # its sweep removes what it keeps longer than keep_s
                    log.warning("sandbox not removed", extra={"run_id": run_id})
            if login is not None:
                await self.logins.revoke(tenant_id, run_id)

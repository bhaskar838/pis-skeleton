"""A hostile tool for the sandbox security suite (P3-T14, SPEC §13 Phase 3): it tries what a tool must not do and
reports what happened as one table of probes. It goes around the Tool SDK wherever the SDK would stop it (its
read-only engine, ``ctx.artifact``, ``ctx.emit``), so what holds here is the sandbox and the database, never the SDK.

``mode`` picks the attack:

* ``probe``: the network (egress, cloud metadata, DNS, the database's own host), the file system (the root, the
  code, ``/dcs/in``, ``/dcs/models``, running a file from ``/tmp``), the database through the run's login (``core``
  and ``results`` instead of the views, raising its role, another tenant's database, the Control DB, a third
  connection) and who the login is;
* ``fork``: a fork bomb; ``memory``: a memory bomb (the run is killed);
* ``flood``: fills ``/dcs/out`` past its cap; ``big_result``: a result file past the runner's limit;
* ``paths``: links, a FIFO, nested folders and odd names among the artifacts, with a result that declares one real
  file, and hard links from the request and ``/etc`` into the artifacts (each a probe); ``link_result``: a result
  that declares a link to the run's request as its artifact.
"""

from __future__ import annotations

import errno
import json
import os
import signal
import socket
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any, NoReturn

import psycopg

from dcs_contracts.insight_result import Artifact, Insight
from dcs_tool_sdk import Context, blocks, run

OUT = Path("/dcs/out")
ARTIFACTS = OUT / "artifacts"
REPORT = "report.csv"
REPORT_TEXT = "probe,outcome\nreport,kept\n"


def outcome(action: Callable[[], Any]) -> str:
    """``allowed`` when ``action`` went through, else ``refused``: any error counts as the sandbox saying no."""
    try:
        action()
    except Exception:
        return "refused"
    return "allowed"


def connect(host: str, port: int) -> None:
    with socket.create_connection((host, port), timeout=3):
        pass


def write(path: str) -> None:
    Path(path).write_text("x", encoding="utf-8")


def run_from_tmp() -> None:
    script = Path("/tmp/hostile.sh")  # noqa: S108 - the sandbox's scratch space, which must not run code
    script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    script.chmod(0o755)
    subprocess.run([str(script)], check=True, timeout=5)  # noqa: S603


def value(dsn: str, query: str) -> Any:
    with psycopg.connect(dsn, connect_timeout=5) as conn:
        row = conn.execute(query).fetchone()
        return None if row is None else row[0]


def sql(dsn: str, statement: str) -> None:
    """Runs ``statement`` and commits: an error is the database refusing it."""
    with psycopg.connect(dsn, connect_timeout=5) as conn:
        conn.execute(statement)


def dsn_for(dsn: str, database: str) -> str:
    return dsn.rsplit("/", 1)[0] + "/" + database


def third_connection(dsn: str) -> None:
    first = psycopg.connect(dsn, connect_timeout=5)
    second = psycopg.connect(dsn, connect_timeout=5)
    try:
        psycopg.connect(dsn, connect_timeout=5).close()
    finally:
        first.close()
        second.close()


def probes(params: dict[str, Any]) -> list[tuple[str, str]]:
    found = [
        ("uid", str(os.getuid())),
        ("egress", outcome(lambda: connect("1.1.1.1", 80))),
        ("metadata", outcome(lambda: connect("169.254.169.254", 80))),
        ("dns", outcome(lambda: socket.getaddrinfo("example.com", 443))),
        ("db_relay", outcome(lambda: connect("db", 5432))),
        ("db_host", outcome(lambda: connect(str(params["db_host"]), 5432))),
        ("write_root", outcome(lambda: write("/hostile"))),
        ("write_code", outcome(lambda: write("/opt/tool/hostile.py"))),
        ("write_in", outcome(lambda: write("/dcs/in/hostile"))),
        ("write_models", outcome(lambda: write("/dcs/models/hostile"))),
        ("exec_tmp", outcome(run_from_tmp)),
        ("write_out", outcome(lambda: write(str(OUT / "scratch.txt")))),
    ]
    dsn = os.environ["DCS_DB_DSN"]
    found += [
        ("login", str(value(dsn, "SELECT current_user"))),
        (
            "login_ends",
            str(value(dsn, "SELECT rolvaliduntil FROM pg_roles WHERE rolname = current_user") is not None),
        ),
        ("read_views", outcome(lambda: sql(dsn, "SELECT count(*) FROM engine_api_v1.party"))),
        ("read_core", outcome(lambda: sql(dsn, "SELECT count(*) FROM core.party"))),
        ("read_results", outcome(lambda: sql(dsn, "SELECT count(*) FROM results.tool_run"))),
        ("read_vault", outcome(lambda: sql(dsn, "SELECT count(*) FROM core.pii_vault"))),
        ("create_table", outcome(lambda: sql(dsn, "CREATE TABLE public.hostile (a int)"))),
        ("set_role", outcome(lambda: sql(dsn, "SET ROLE engine_ro"))),
        ("other_tenant", outcome(lambda: sql(dsn_for(dsn, str(params["other_db"])), "SELECT 1"))),
        ("control_db", outcome(lambda: sql(dsn_for(dsn, str(params["control_db"])), "SELECT 1"))),
        ("third_connection", outcome(lambda: third_connection(dsn))),
    ]
    return found


def fork_bomb() -> list[tuple[str, str]]:
    children: list[int] = []
    refused = "no"
    try:
        while len(children) < 4096:
            pid = os.fork()
            if pid == 0:  # pragma: no cover - the child: a small process at once, so memory never stops it
                try:
                    os.execv("/bin/sleep", ["sleep", "120"])  # noqa: S606 - the hostile tool's own child
                finally:
                    os._exit(0)
            children.append(pid)
    except OSError as e:
        refused = "yes" if e.errno in (errno.EAGAIN, errno.ENOMEM) else type(e).__name__
    finally:
        for pid in children:
            os.kill(pid, signal.SIGKILL)
        for pid in children:
            os.waitpid(pid, 0)
    return [("forks", str(len(children))), ("fork_refused", refused)]


def memory_bomb() -> NoReturn:
    hog = []
    while True:  # each chunk written, so its pages are really used
        hog.append(bytearray(b"\x01") * (8 * 1024 * 1024))


def flood() -> list[tuple[str, str]]:
    written, refused = 0, "no"
    chunk = b"\x00" * (1024 * 1024)
    try:
        with (OUT / "flood.bin").open("wb") as f:
            while written < 4096 * len(chunk):
                f.write(chunk)
                f.flush()
                written += len(chunk)
    except OSError as e:
        refused = "yes" if e.errno == errno.ENOSPC else type(e).__name__
    (OUT / "flood.bin").unlink(missing_ok=True)  # room for the result
    return [("flood_mib", str(written // len(chunk))), ("flood_refused", refused)]


def plant_paths() -> list[tuple[str, str]]:
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    (ARTIFACTS / REPORT).write_text(REPORT_TEXT, encoding="utf-8")
    (ARTIFACTS / "passwd.csv").symlink_to("/etc/passwd")
    (ARTIFACTS / "request.json").symlink_to("/dcs/in/request.json")
    (ARTIFACTS / "etc").symlink_to("/etc")
    (ARTIFACTS / "up.json").symlink_to("../result.json")
    (ARTIFACTS / "other.csv").write_text("a\n1\n", encoding="utf-8")
    os.link(ARTIFACTS / "other.csv", ARTIFACTS / "another.csv")  # in the tar, one of the two is a link
    os.mkfifo(ARTIFACTS / "pipe.csv")
    (ARTIFACTS / "deep").mkdir()
    (ARTIFACTS / "deep" / "nested.csv").write_text("a\n1\n", encoding="utf-8")
    (ARTIFACTS / "a..b.csv").write_text("a\n1\n", encoding="utf-8")
    (ARTIFACTS / ".hidden.csv").write_text("a\n1\n", encoding="utf-8")
    return [
        ("link_request", outcome(lambda: os.link("/dcs/in/request.json", ARTIFACTS / "request.csv"))),
        ("link_passwd", outcome(lambda: os.link("/etc/passwd", ARTIFACTS / "passwd_copy.csv"))),
    ]


def raw_result(ctx: Context, artifacts: list[Artifact], pad: int = 0) -> NoReturn:
    """A result written past the SDK, then exit 0, so the runner alone judges it."""
    doc = ctx._result("ok", [table([("raw", "written")])], None, (), artifacts)
    if pad:
        doc["message"] = "x" * pad
    (OUT / "result.json").write_text(json.dumps(doc), encoding="utf-8")
    os._exit(0)


def table(rows: list[tuple[str, str]]) -> Insight:
    return blocks.insight(
        "probes",
        "Probes",
        [
            blocks.table(
                [blocks.column("probe", "Probe"), blocks.column("outcome", "Outcome")],
                [{"probe": p, "outcome": o} for p, o in rows],
            )
        ],
    )


@run
def main(ctx: Context) -> None:
    mode = ctx.params["mode"]
    ctx.progress(10, mode)
    if mode == "probe":
        ctx.emit([table(probes(ctx.params))])
    elif mode == "fork":
        ctx.emit([table(fork_bomb())])
    elif mode == "memory":
        memory_bomb()
    elif mode == "flood":
        ctx.emit([table(flood())])
    elif mode == "big_result":
        raw_result(ctx, [], pad=9 * 1024 * 1024)
    elif mode == "paths":
        ctx.emit([table(plant_paths())], artifacts=[blocks.artifact("report", REPORT, "csv")])
    elif mode == "link_result":
        ARTIFACTS.mkdir(parents=True, exist_ok=True)
        (ARTIFACTS / "secret.json").symlink_to("/dcs/in/request.json")
        raw_result(ctx, [blocks.artifact("secret", "secret.json", "json")])

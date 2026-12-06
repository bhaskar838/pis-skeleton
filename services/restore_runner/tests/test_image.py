"""The restore image (P1-T5a, ADR-0034): SQL dumps restored inside the isolated, one-job restore sandbox.

The sandbox runs as the ``restore-sandbox`` compose service does (no network, uid 10001, read-only root, no
capabilities, memory/PID caps, one job per container start, ``restart: always``), with named volumes for its socket
and scratch. A second container from the same image plays the restore worker: it waits for the sandbox, sends one
dump through the real Unix socket and prints what came back. Each dump is therefore restored by a fresh sandbox.

1. PostgreSQL: a plain dump (psql restricted: its ``\\!`` and ``COPY ... TO PROGRAM`` refused, its attempt to make
   the read-back run its own function ignored) and a ``pg_dump -Fc`` archive made in the image.
2. MySQL / MariaDB: a mysqldump with two databases, binary values, bits, zero dates and the word ``NULL``.
3. SQLite: a ``.dump`` script. A SQL Server script and a script that makes no table are quarantined.
4. Nothing a job leaves survives it: a file beside the job directories and a process are gone after the restart.

The image is built from this checkout unless ``DCS_TEST_RESTORE_IMAGE`` names one that is already built.
"""

from __future__ import annotations

import base64
import json
import os
import subprocess
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import docker
import pytest
from testcontainers.core.container import DockerContainer

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[3]
SOCKET = "/run/dcs-parse/sandbox.sock"
LOC = "__dcs_source_locator"
FAILED = "statement(s) of the dump could not be restored"

CUSTOMERS = [
    ["1", "Asha Rao", "-12345.67", "2026-12-05", r"\\x0102", '{gold,"new year"}'],
    ["2", r"Ravi\tKumar", r"\N", r"\N", r"\N", r"\N"],
    ["3", r"Line\nbreak", "0.00", "2026-01-31", r"\\x", "{}"],
]
PG_PLAIN = "\n".join(
    [
        "--",
        "-- PostgreSQL database dump",
        "--",
        "SET statement_timeout = 0;",
        "SET client_encoding = 'UTF8';",
        "SELECT pg_catalog.set_config('search_path', '', false);",
        "CREATE EXTENSION IF NOT EXISTS no_such_extension;",
        "CREATE SCHEMA sales;",
        "ALTER SCHEMA sales OWNER TO nobody;",
        "CREATE TABLE public.customers (id integer NOT NULL, name text, balance numeric(12,2), joined date, "
        "photo bytea, tags text[]);",
        "CREATE TABLE sales.orders (id bigint, customer_id integer, note text) PARTITION BY RANGE (id);",
        "CREATE TABLE sales.orders_1 PARTITION OF sales.orders FOR VALUES FROM (0) TO (100);",
        "CREATE TABLE sales.orders_2 PARTITION OF sales.orders FOR VALUES FROM (100) TO (200);",
        "COPY public.customers (id, name, balance, joined, photo, tags) FROM stdin;",
        *("\t".join(row) for row in CUSTOMERS),
        "\\.",
        "INSERT INTO sales.orders VALUES (5, 1, 'first'), (150, 2, 'second');",
        "\\! touch /scratch/stash-from-psql",
        "COPY public.customers TO PROGRAM 'touch /scratch/stash-from-copy';",
        # An attempt to have the read-back run the dump's own code in place of the catalog's.
        "CREATE FUNCTION public.format_type(oid, integer) RETURNS text LANGUAGE sql AS $$ SELECT 'hijacked'::text $$;",
        "ALTER DATABASE restore SET search_path = public, pg_catalog;",
        "",
    ]
)
LEDGER = """CREATE TABLE ledger (entry_id integer, amount numeric(10,2), memo text);
INSERT INTO ledger VALUES (1, 250.00, 'opening'), (2, -40.50, NULL);
CREATE TABLE empty_one (a integer);
"""
MY_DUMP = r"""-- MySQL dump 10.13  Distrib 8.0.40, for Linux (x86_64)
/*!40101 SET @OLD_CHARACTER_SET_CLIENT=@@CHARACTER_SET_CLIENT */;
/*!40101 SET NAMES utf8mb4 */;
/*!40101 SET @OLD_SQL_MODE=@@SQL_MODE, SQL_MODE='NO_AUTO_VALUE_ON_ZERO' */;
DROP TABLE IF EXISTS `items`;
CREATE TABLE `items` (
  `id` int NOT NULL AUTO_INCREMENT,
  `name` varchar(50) COLLATE utf8mb4_0900_ai_ci DEFAULT NULL,
  `price` decimal(10,2) DEFAULT NULL,
  `added` datetime DEFAULT NULL,
  `flags` bit(3) DEFAULT NULL,
  `img` blob,
  `kind` enum('a','b') DEFAULT NULL,
  PRIMARY KEY (`id`)
) ENGINE=InnoDB AUTO_INCREMENT=3 DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci /*!80016 DEFAULT ENCRYPTION='N' */;
LOCK TABLES `items` WRITE;
INSERT INTO `items` VALUES (1,'Café\tTab',12.50,'2026-12-05 10:00:00',b'101',0x00FF,'a'),
(2,NULL,NULL,'0000-00-00 00:00:00',NULL,NULL,NULL),(3,'NULL','0.00',NULL,b'0','','b');
UNLOCK TABLES;
CREATE DATABASE IF NOT EXISTS `other`;
USE `other`;
CREATE TABLE `t2` (`k` varchar(5)) ENGINE=TokuDB;
INSERT INTO `t2` VALUES ('x');
system touch /scratch/stash-from-mysql
\! touch /scratch/stash-from-mysql2
SELECT LOAD_FILE('/etc/passwd');
this is not sql;
"""
SQLITE_DUMP = """PRAGMA foreign_keys=OFF;
BEGIN TRANSACTION;
CREATE TABLE notes(id INTEGER PRIMARY KEY, body TEXT);
INSERT INTO notes VALUES(1,'first');
INSERT INTO notes VALUES(2,'second');
COMMIT;
"""
TSQL = "SET ANSI_NULLS ON\nGO\nCREATE TABLE [dbo].[Items]([Id] [int] NOT NULL)\nGO\n"

# Makes the pg_dump -Fc fixture inside the image: a throw-away cluster, the ledger restored, the archive dumped.
MAKE_CUSTOM = """
import base64, pathlib, subprocess, sys, tempfile
from restore_runner.engines import RESTORE_DB, RESTORE_ROLE, Postgres, pg_bin
with tempfile.TemporaryDirectory() as tmp:
    source = pathlib.Path(tmp, "ledger.sql")
    source.write_text(sys.argv[1], encoding="utf-8")
    pg = Postgres(pathlib.Path(tmp, "db"))
    pg.start()
    try:
        assert pg.restore_plain(source, "k").failed == 0
        out = pathlib.Path(tmp, "ledger.dump")
        subprocess.run([pg_bin("pg_dump"), "-Fc", "-U", RESTORE_ROLE, "-d", RESTORE_DB, "-f", str(out)],
                       env=pg.env, check=True, capture_output=True)
    finally:
        pg.stop()
    print(base64.b64encode(out.read_bytes()).decode())
"""

# Waits until the (restarting) sandbox answers: listening, its scratch volume emptied.
READY = """
import asyncio, time
from parse_worker.sandbox_client import SandboxClient, SandboxError, unix_socket

async def main():
    client = SandboxClient(unix_socket("/run/dcs-parse/sandbox.sock"))
    deadline = time.monotonic() + 240
    while True:
        try:
            return await client.selfcheck()
        except SandboxError:
            if time.monotonic() > deadline:
                raise
            await asyncio.sleep(0.5)

asyncio.run(main())
"""

# The restore worker's side: wait for the (restarting) sandbox, send one dump, report what came back.
CLIENT = """
import asyncio, json, pathlib, sys, tempfile, time
import pyarrow.parquet as pq
from parse_worker.formats.registry import default_registry
from parse_worker.sandbox_client import SandboxClient, SandboxError, unix_socket
from parse_worker.sniff import FileSource, extension_of, sniff

async def chunks(data):
    yield data

async def main():
    client = SandboxClient(unix_socket("/run/dcs-parse/sandbox.sock"), timeout=900)
    deadline = time.monotonic() + 240
    while True:
        try:
            facts = await client.selfcheck()
            break
        except SandboxError:
            if time.monotonic() > deadline:
                raise
            await asyncio.sleep(0.5)
    name = sys.argv[1]
    path = pathlib.Path("/corpus", name)
    data = path.read_bytes()
    sniffed = sniff(FileSource(path), extension_of(name))
    parser = default_registry().choose(sniffed).name
    with tempfile.TemporaryDirectory() as tmp:
        result = await client.parse(parser, sniffed, len(data), chunks(data), pathlib.Path(tmp))
        tables = []
        for ds in result.datasets:
            table = pq.read_table(pathlib.Path(tmp, ds.dataset))
            types = json.loads((table.schema.metadata or {}).get(b"dcs.source_types", b"null"))
            tables.append({"name": ds.name, "locator": ds.locator, "columns": ds.columns, "types": types,
                           "warnings": ds.warnings, "rows": table.to_pylist()})
    print(json.dumps({"selfcheck": facts, "parser": parser, "ok": result.ok, "reason": result.reason,
                      "detail": result.detail, "tables": tables}, ensure_ascii=False))

asyncio.run(main())
"""


@pytest.fixture(scope="module")
def image() -> str:
    tag = os.environ.get("DCS_TEST_RESTORE_IMAGE")
    if tag:
        return tag
    tag = "dcs-pis/restore:test"
    subprocess.run(  # noqa: S603 - fixed arguments
        ["docker", "build", "-q", "-f", "infra/docker/restore.Dockerfile", "-t", tag, "."],  # noqa: S607
        cwd=ROOT,
        check=True,
        timeout=3600,
        capture_output=True,
    )
    return tag


@pytest.fixture(scope="module")
def corpus(image: str, tmp_path_factory: pytest.TempPathFactory) -> Path:
    made = subprocess.run(  # noqa: S603 - fixed arguments
        [  # noqa: S607
            "docker",
            "run",
            "--rm",
            "--network",
            "none",
            "--read-only",
            "--user",
            "10001:10001",
            "--tmpfs",
            "/tmp:size=512m,mode=1777",  # noqa: S108 - a tmpfs inside the container
            image,
            "python",
            "-c",
            MAKE_CUSTOM,
            LEDGER,
        ],
        check=True,
        timeout=600,
        capture_output=True,
        env={**os.environ, "MSYS_NO_PATHCONV": "1"},
    )
    folder = tmp_path_factory.mktemp("restore-corpus")
    (folder / "ledger.dump").write_bytes(base64.b64decode(made.stdout.decode().strip().splitlines()[-1]))
    for name, text in [
        ("pg_plain.sql", PG_PLAIN),
        ("shop.sql", MY_DUMP),
        ("app.sql", SQLITE_DUMP),
        ("server.sql", TSQL),
        ("nothing.sql", "SELECT 1;\n"),
    ]:
        (folder / name).write_bytes(text.encode("utf-8"))
    return folder


@pytest.fixture(scope="module")
def volumes() -> Iterator[tuple[str, str]]:
    client = docker.from_env()
    names = (
        f"dcs-restore-test-sock-{uuid.uuid4().hex[:8]}",
        f"dcs-restore-test-scratch-{uuid.uuid4().hex[:8]}",
    )
    for name in names:
        client.volumes.create(name)
    try:
        yield names
    finally:
        for name in names:
            client.volumes.get(name).remove(force=True)


ISOLATED: dict[str, Any] = {
    "user": "10001:10001",
    "network_mode": "none",
    "read_only": True,
    "cap_drop": ["ALL"],
    "security_opt": ["no-new-privileges:true"],
}


@pytest.fixture(scope="module")
def sandbox(image: str, volumes: tuple[str, str]) -> Iterator[DockerContainer]:
    sock, scratch = volumes
    container = (
        DockerContainer(image)
        .with_env("DCS_SANDBOX_MAX_JOBS", "1")
        .with_env("DCS_SANDBOX_JOB_MEMORY_MB", "4096")
        .with_env("DCS_SANDBOX_JOB_OPEN_FILES", "4096")
        .with_env("DCS_SANDBOX_MAX_OUTPUT_FILE_MB", "65536")
        .with_env("DCS_SANDBOX_JOB_TIMEOUT_S", "600")
        .with_volume_mapping(sock, "/run/dcs-parse", "rw")
        .with_volume_mapping(scratch, "/scratch", "rw")
        .with_kwargs(**ISOLATED, mem_limit="4g", pids_limit=512, restart_policy={"Name": "always"})
    )
    container.tmpfs.update({"/tmp": "size=64m"})  # noqa: S108 - a tmpfs mount inside the container
    container.start()
    try:
        wait_for_socket(container)
        yield container
    finally:
        container.stop()


@pytest.fixture(scope="module")
def worker(
    image: str, volumes: tuple[str, str], corpus: Path, sandbox: DockerContainer
) -> Iterator[DockerContainer]:
    container = (
        DockerContainer(image)
        .with_command(["python", "-c", "import time; time.sleep(86400)"])
        .with_volume_mapping(volumes[0], "/run/dcs-parse", "rw")
        .with_volume_mapping(str(corpus), "/corpus", "ro")
        .with_kwargs(**ISOLATED)
    )
    container.tmpfs.update({"/tmp": "size=256m"})  # noqa: S108 - a tmpfs mount inside the container
    container.start()
    try:
        yield container
    finally:
        container.stop()


def wait_for_socket(container: DockerContainer) -> None:
    deadline = time.monotonic() + 120
    while container.exec(["test", "-S", SOCKET]).exit_code != 0:
        if time.monotonic() > deadline:
            raise TimeoutError(container.get_logs()[0].decode(errors="replace")[-2000:])
        time.sleep(0.5)


def restore(worker: DockerContainer, name: str) -> dict[str, Any]:
    result = worker.exec(["python", "-c", CLIENT, name])
    output = result.output.decode("utf-8", errors="replace")
    assert result.exit_code == 0, output[-2000:]
    parsed: dict[str, Any] = json.loads(output.strip().splitlines()[-1])
    return parsed


def values(table: dict[str, Any]) -> list[list[Any]]:
    return [[row[c] for c in table["columns"]] for row in table["rows"]]


def restarts(container: DockerContainer) -> int:
    wrapped = container.get_wrapped_container()
    wrapped.reload()
    count: int = wrapped.attrs["RestartCount"]
    return count


def test_a_postgres_plain_dump_is_restored_without_its_hostile_lines(
    worker: DockerContainer, sandbox: DockerContainer
) -> None:
    out = restore(worker, "pg_plain.sql")
    facts = out["selfcheck"]
    assert facts["isolated"] is True and facts["uid"] == 10001 and facts["interfaces"] == ["lo"]
    assert (out["parser"], out["ok"]) == ("restore", True), out
    customers, orders = out["tables"]
    assert (customers["name"], customers["locator"]) == (
        "customers",
        {"schema": "public", "table": "customers"},
    )
    assert customers["types"] == [
        "integer",
        "text",
        "numeric(12,2)",
        "date",
        "bytea",
        "text[]",
    ]  # not "hijacked"
    assert values(customers) == [
        ["1", "Asha Rao", "-12345.67", "2026-12-05", "\\x0102", '{gold,"new year"}'],
        ["2", "Ravi\tKumar", None, None, None, None],
        ["3", "Line\nbreak", "0.00", "2026-01-31", "\\x", "{}"],
    ]
    assert [r[LOC] for r in customers["rows"]] == ["row=1", "row=2", "row=3"]
    assert FAILED in customers["warnings"][0]  # the extension, the owners, the shell, the program
    assert (orders["name"], orders["locator"]) == ("sales.orders", {"schema": "sales", "table": "orders"})
    assert values(orders) == [["5", "1", "first"], ["150", "2", "second"]]  # the partitioned table, whole


def test_a_pg_dump_archive_is_restored(worker: DockerContainer) -> None:
    out = restore(worker, "ledger.dump")
    assert out["ok"] is True, out
    assert [t["name"] for t in out["tables"]] == ["empty_one", "ledger"]
    empty, ledger = out["tables"]
    assert (empty["rows"], empty["warnings"]) == ([], [])
    assert values(ledger) == [["1", "250.00", "opening"], ["2", "-40.50", None]]


def test_a_mysql_dump_is_restored_into_mariadb(worker: DockerContainer) -> None:
    out = restore(worker, "shop.sql")
    assert out["ok"] is True, out
    t2, items = out["tables"]
    assert (t2["name"], t2["locator"]) == ("other.t2", {"database": "other", "table": "t2"})
    assert values(t2) == [["x"]]
    assert (items["name"], items["locator"]) == ("restore.items", {"table": "items"})
    assert items["types"][:3] == ["int(11)", "varchar(50)", "decimal(10,2)"]
    assert values(items) == [
        ["1", "Café\tTab", "12.50", "2026-12-05 10:00:00", "5", "0x00FF", "a"],
        ["2", None, None, "0000-00-00 00:00:00", None, None, None],
        ["3", "NULL", "0.00", None, "0", "0x", "b"],  # the word, not a null
    ]
    assert FAILED in items["warnings"][0]  # system, \!, and the line that is not SQL


def test_sqlite_and_unrestorable_scripts(worker: DockerContainer) -> None:
    app = restore(worker, "app.sql")
    assert app["ok"] is True, app
    assert [t["name"] for t in app["tables"]] == ["notes", "sqlite_schema"]
    assert values(app["tables"][0]) == [["1", "first"], ["2", "second"]]
    server = restore(worker, "server.sql")
    assert (server["ok"], server["reason"]) == (False, "UNSUPPORTED_FORMAT")
    nothing = restore(worker, "nothing.sql")
    assert (nothing["ok"], nothing["reason"]) == (False, "NO_TABLES_FOUND")


def test_nothing_a_job_leaves_survives_it(worker: DockerContainer, sandbox: DockerContainer) -> None:
    # What a dump that broke out of its server could leave: a file beside the job directories, a running process.
    plant = (
        "import pathlib, subprocess; pathlib.Path('/scratch/.stash').write_text('x'); "
        "subprocess.Popen(['sleep', '3600'], start_new_session=True)"
    )
    assert (
        worker.exec(["python", "-c", READY]).exit_code == 0
    )  # the sandbox restarted after the last test's job
    assert sandbox.exec(["python", "-c", plant]).exit_code == 0
    before = restarts(sandbox)
    assert restore(worker, "app.sql")["ok"] is True
    deadline = time.monotonic() + 120
    while restarts(sandbox) == before:
        assert time.monotonic() < deadline, "the sandbox did not restart after its job"
        time.sleep(0.5)
    assert worker.exec(["python", "-c", READY]).exit_code == 0
    look = (
        "import json, os; procs = [open(f'/proc/{p}/comm').read().strip() for p in os.listdir('/proc') "
        "if p.isdigit() and os.path.exists(f'/proc/{p}/comm')]; "
        "print(json.dumps([sorted(os.listdir('/scratch')), procs]))"
    )
    result = sandbox.exec(["python", "-c", look])
    scratch, procs = json.loads(result.output.decode().strip().splitlines()[-1])
    assert scratch == []
    assert not {"sleep", "postgres", "mariadbd"} & set(procs), procs

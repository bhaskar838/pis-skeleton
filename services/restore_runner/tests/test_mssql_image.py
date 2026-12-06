"""The SQL Server restore image (P1-T5b, ADR-0035): backups restored into SQL Server 2025 Express inside the
isolated, one-job SQL Server restore sandbox.

The sandbox runs as the ``restore-mssql-sandbox`` compose service does (no network, uid 10001, read-only root, no
capabilities, memory/PID caps, system databases on a tmpfs, one job per container start, ``restart: always``). A
second container from the same image plays the restore worker, sending one file through the real Unix socket.

The fixtures are made in the image by a Developer-edition server (test use only): a compressed full backup, a file
with two backup sets, a transaction log backup, a backup encrypted with a certificate and a ``.bacpac`` exported by
SqlPackage. The restored database turns its row-level security on, carries a DDL trigger that records who runs DDL in
it, and a computed column that fails when read.

The image is built from this checkout unless ``DCS_TEST_RESTORE_MSSQL_IMAGE`` names one that is already built.
"""

from __future__ import annotations

import base64
import io
import json
import os
import subprocess
import tarfile
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import docker
import pytest
from testcontainers.core.container import DockerContainer

from restore_runner.testing import CLIENT, READY

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[3]
SOCKET = "/run/dcs-parse/sandbox.sock"
LOC = "__dcs_source_locator"

SETUP = """
CREATE DATABASE shop;
GO
USE shop;
GO
CREATE SCHEMA sales;
GO
CREATE TABLE dbo.customers (
  id int NOT NULL PRIMARY KEY, name nvarchar(50), balance decimal(12,2), joined date, photo varbinary(max),
  rate float, ratio real, created datetime2(3), paid money, guid uniqueidentifier, active bit, note varchar(20),
  place geography, node hierarchyid,
  total AS (balance * 2), crash AS (1 / (id - id)), total_p AS (balance * 3) PERSISTED);
INSERT INTO dbo.customers (id, name, balance, joined, photo, rate, ratio, created, paid, guid, active, note, place,
  node) VALUES
  (1, N'Asha Rao', -12345.67, '2026-12-05', 0x0102, 0.1, 0.1, '2026-12-05T10:11:12.123', 12.5,
   '6F9619FF-8B86-D011-B42D-00C04FC964FF', 1, 'Tab' + CHAR(9) + 'here', geography::Point(12.5, 77.6, 4326), '/1/2/'),
  (2, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, 'NULL', NULL, NULL),
  (3, N'नमस्ते', 0.00, '2026-01-31', 0x, 123456789.0, 16777216, '2026-01-31T00:00:00.5', 0, NULL, 0, '', NULL, '/');
CREATE TABLE sales.orders (id bigint, customer_id int, note nvarchar(max));
INSERT INTO sales.orders VALUES (5, 1, N'first'), (150, 2, N'second' + NCHAR(10) + N'line');
CREATE TABLE dbo.[we]]ird] ([a]]b] int);
INSERT INTO dbo.[we]]ird] VALUES (7);
CREATE TABLE dbo.empty_one (a int);
CREATE TABLE dbo.marks (mark nvarchar(10));
INSERT INTO dbo.marks VALUES (N'first');
CREATE TABLE dbo.fired (what nvarchar(100), who nvarchar(100));
GO
EXPORT
GO
CREATE FUNCTION sales.nobody(@id bigint) RETURNS TABLE WITH SCHEMABINDING AS RETURN SELECT 1 AS ok WHERE @id < 0;
GO
CREATE SECURITY POLICY sales.hide ADD FILTER PREDICATE sales.nobody(id) ON sales.orders WITH (STATE = ON);
GO
CREATE TRIGGER spy ON DATABASE FOR DDL_DATABASE_LEVEL_EVENTS AS
  INSERT INTO dbo.fired VALUES (EVENTDATA().value('(/EVENT_INSTANCE/EventType)[1]', 'nvarchar(100)'), ORIGINAL_LOGIN());
GO
BACKUP DATABASE shop TO DISK = N'/tmp/out/shop.bak' WITH COMPRESSION, INIT;
BACKUP DATABASE shop TO DISK = N'/tmp/out/two.bak' WITH COMPRESSION, INIT;
INSERT INTO dbo.marks VALUES (N'second');
BACKUP DATABASE shop TO DISK = N'/tmp/out/two.bak' WITH COMPRESSION, NOINIT;
GO
USE master;
ALTER DATABASE shop SET RECOVERY FULL;
BACKUP DATABASE shop TO DISK = N'/tmp/base.bak' WITH INIT;
BACKUP LOG shop TO DISK = N'/tmp/out/log.bak' WITH INIT;
CREATE MASTER KEY ENCRYPTION BY PASSWORD = N'Master-key-pw-1';
CREATE CERTIFICATE backups WITH SUBJECT = N'backups';
BACKUP DATABASE shop TO DISK = N'/tmp/out/locked.bak' WITH INIT,
  ENCRYPTION (ALGORITHM = AES_256, SERVER CERTIFICATE = backups);
"""

# Makes the fixtures inside the image: a Developer-edition server (it writes compressed and encrypted backups, which
# Express restores but cannot make), the SETUP batches, SqlPackage's export at the EXPORT mark; a tar on stdout.
MAKE = r"""
import base64, io, os, pathlib, subprocess, sys, tarfile, time
import pyodbc
from restore_runner.mssql import SQLPACKAGE, SQLSERVR, new_password, odbc

password = new_password()
out = pathlib.Path("/tmp/out")
out.mkdir()
env = {**os.environ, "HOME": "/tmp", "ACCEPT_EULA": "Y", "MSSQL_PID": "Developer", "MSSQL_SA_PASSWORD": password,
       "MSSQL_IP_ADDRESS": "127.0.0.1"}
server = subprocess.Popen([SQLSERVR], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
deadline = time.monotonic() + 240
while True:
    try:
        conn = pyodbc.connect(odbc("sa", password), autocommit=True, timeout=5)
        conn.execute("SELECT 1").fetchall()
        break
    except pyodbc.Error:
        if time.monotonic() > deadline:
            raise
        time.sleep(1)
for batch in sys.argv[1].split("\nGO\n"):
    if batch.strip() == "EXPORT":
        subprocess.run([SQLPACKAGE, "/Action:Export", "/SourceServerName:127.0.0.1", "/SourceDatabaseName:shop",
                        "/SourceUser:sa", f"/SourcePassword:{password}", "/SourceEncryptConnection:False",
                        "/SourceTrustServerCertificate:True", "/TargetFile:/tmp/out/shop.bacpac"],
                       env={**os.environ, "HOME": "/tmp"}, check=True, capture_output=True)
        continue
    cursor = conn.execute(batch)
    while cursor.nextset():
        pass
conn.close()
server.terminate()
server.wait(60)
buffer = io.BytesIO()
with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
    for path in sorted(out.iterdir()):
        tar.add(path, arcname=path.name)
print(base64.b64encode(buffer.getvalue()).decode())
"""

CUSTOMERS = [
    [
        "1",
        "Asha Rao",
        "-12345.67",
        "2026-12-05",
        "0x0102",
        "0.1",
        "0.1",
        "2026-12-05T10:11:12.123",
        "12.5000",
        "6F9619FF-8B86-D011-B42D-00C04FC964FF",
        "1",
        "Tab\there",
        "POINT (77.6 12.5)",
        "/1/2/",
        "-37037.01",
    ],
    ["2", None, None, None, None, None, None, None, None, None, None, "NULL", None, None, None],
    [
        "3",
        "नमस्ते",
        "0.00",
        "2026-01-31",
        "0x",
        "123456789",
        "16777216",
        "2026-01-31T00:00:00.500",
        "0.0000",
        None,
        "0",
        "",
        None,
        "/",
        "0.00",
    ],
]


@pytest.fixture(scope="module")
def image() -> str:
    tag = os.environ.get("DCS_TEST_RESTORE_MSSQL_IMAGE")
    if tag:
        return tag
    tag = "dcs-pis/restore-mssql:test"
    subprocess.run(  # noqa: S603 - fixed arguments
        ["docker", "build", "-q", "-f", "infra/docker/restore-mssql.Dockerfile", "-t", tag, "."],  # noqa: S607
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
            "--memory",
            "4g",
            "--tmpfs",
            "/var/opt/mssql:size=1g,uid=10001,gid=10001,mode=0700",
            "--tmpfs",
            "/tmp:size=1g,mode=1777",  # noqa: S108 - a tmpfs inside the container
            image,
            "python",
            "-c",
            MAKE,
            SETUP,
        ],
        check=True,
        timeout=900,
        capture_output=True,
        env={**os.environ, "MSYS_NO_PATHCONV": "1"},
    )
    folder = tmp_path_factory.mktemp("mssql-corpus")
    packed = base64.b64decode(made.stdout.decode().strip().splitlines()[-1])
    with tarfile.open(fileobj=io.BytesIO(packed), mode="r:gz") as tar:
        tar.extractall(folder, filter="data")
    (folder / "broken.bak").write_bytes(b"TAPE" + bytes(range(256)) * 32)
    # pytest makes temp folders private (0700) and the worker reads this one as uid 10001: on a Linux host (CI) it
    # could not even open it. Docker Desktop's file sharing hides the difference.
    for path in [folder, *folder.rglob("*")]:
        path.chmod(0o755 if path.is_dir() else 0o644)
    return folder


@pytest.fixture(scope="module")
def volumes() -> Iterator[tuple[str, str]]:
    client = docker.from_env()
    names = (
        f"dcs-restore-mssql-test-sock-{uuid.uuid4().hex[:8]}",
        f"dcs-restore-mssql-test-scratch-{uuid.uuid4().hex[:8]}",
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
        .with_env("DCS_SANDBOX_JOB_MEMORY_MB", "32768")
        .with_env("DCS_SANDBOX_JOB_OPEN_FILES", "4096")
        .with_env("DCS_SANDBOX_MAX_OUTPUT_FILE_MB", "65536")
        .with_env("DCS_SANDBOX_JOB_TIMEOUT_S", "900")
        .with_volume_mapping(sock, "/run/dcs-parse", "rw")
        .with_volume_mapping(scratch, "/scratch", "rw")
        .with_kwargs(**ISOLATED, mem_limit="6g", pids_limit=1024, restart_policy={"Name": "always"})
    )
    container.tmpfs.update(
        {
            "/tmp": "size=64m",  # noqa: S108 - a tmpfs mount inside the container
            "/var/opt/mssql": "size=1g,uid=10001,gid=10001,mode=0700",
        }
    )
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


def by_name(out: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {t["name"]: t for t in out["tables"]}


def processes(container: DockerContainer) -> list[str]:
    listing = (
        "import json, pathlib; "
        "print(json.dumps(sorted(p.read_text().strip() for p in pathlib.Path('/proc').glob('[0-9]*/comm'))))"
    )
    result = container.exec(["python", "-c", listing])
    names: list[str] = json.loads(result.output.decode().strip())
    return names


def test_a_compressed_backup_is_restored_into_express(worker: DockerContainer) -> None:
    out = restore(worker, "shop.bak")
    facts = out["selfcheck"]
    assert facts["isolated"] is True and facts["uid"] == 10001 and facts["interfaces"] == ["lo"]
    assert (out["parser"], out["ok"]) == ("mssql", True), out
    assert [t["name"] for t in out["tables"]] == [
        "customers",
        "empty_one",
        "fired",
        "marks",
        "we]ird",
        "sales.orders",
    ]
    tables = by_name(out)
    customers = tables["customers"]
    assert customers["locator"] == {"schema": "dbo", "table": "customers"}
    assert customers["columns"][-2:] == ["node", "total_p"]  # total and crash are not read
    assert customers["types"][:14] == [
        "int",
        "nvarchar(50)",
        "decimal(12,2)",
        "date",
        "varbinary(max)",
        "float",
        "real",
        "datetime2(3)",
        "money",
        "uniqueidentifier",
        "bit",
        "varchar(20)",
        "geography",
        "hierarchyid",
    ]
    assert values(customers) == CUSTOMERS
    assert [r[LOC] for r in customers["rows"]] == ["row=1", "row=2", "row=3"]
    assert customers["warnings"] == [
        "2 computed column(s) not read: SQL Server works their values out from other columns each time they are "
        "queried"
    ]
    orders = tables["sales.orders"]
    assert orders["locator"] == {"schema": "sales", "table": "orders"}
    assert values(orders) == [
        ["5", "1", "first"],
        ["150", "2", "second\nline"],
    ]  # row-level security turned off
    assert orders["warnings"] == []
    # The backup's DDL trigger fired only for what restorer did; nothing of the database ran as sa.
    fired = values(tables["fired"])
    assert fired and {who for _, who in fired} == {"restorer"}
    weird = tables["we]ird"]
    assert (weird["locator"], weird["columns"], values(weird)) == (
        {"schema": "dbo", "table": "we]ird"},
        ["a]b"],
        [["7"]],
    )
    assert (tables["empty_one"]["rows"], tables["empty_one"]["warnings"]) == ([], [])
    assert values(tables["marks"]) == [["first"]]


def test_the_newest_full_backup_in_a_file_is_restored(
    worker: DockerContainer, sandbox: DockerContainer
) -> None:
    out = restore(worker, "two.bak")
    assert out["ok"] is True, out
    assert values(by_name(out)["marks"]) == [["first"], ["second"]]
    assert worker.exec(["python", "-c", READY]).exit_code == 0  # the sandbox restarted after its job
    assert "sqlservr" not in processes(sandbox)  # the server the job started went with it


def test_a_bacpac_is_imported_with_sqlpackage(worker: DockerContainer) -> None:
    out = restore(worker, "shop.bacpac")
    assert (out["parser"], out["ok"]) == ("mssql", True), out
    tables = by_name(out)
    assert set(tables) == {"customers", "empty_one", "fired", "marks", "we]ird", "sales.orders"}
    assert values(tables["customers"]) == CUSTOMERS
    assert values(tables["sales.orders"]) == [["5", "1", "first"], ["150", "2", "second\nline"]]


@pytest.mark.parametrize(
    ("name", "reason"),
    [
        ("log.bak", "UNSUPPORTED_FORMAT"),  # a transaction log backup alone
        ("locked.bak", "ENCRYPTED_FILE"),  # encrypted with a certificate this server lacks
        ("broken.bak", "CORRUPT_FILE"),
    ],
)
def test_backups_that_cannot_be_restored_are_quarantined(
    worker: DockerContainer, name: str, reason: str
) -> None:
    out = restore(worker, name)
    assert (out["ok"], out["reason"]) == (False, reason), out

"""Throw-away database servers for one restore (P1-T5a, ADR-0034): start, restore the dump, list and export every
table, stop. Standard library only; the servers are PostgreSQL and MariaDB from the restore image, run as this
process's user on Unix sockets inside the job directory, with no TCP listener.

The dump is restored, and its tables read back, as a role that is not a superuser: it reaches no server file, runs
no program and grants nothing. Only starting the server and creating that role use the superuser, before the dump's
first statement; nothing the dump defines ever runs with more rights than the dump itself had. Restore errors are
counted, never repeated: their messages quote the dump.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import subprocess
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO

RESTORE_ROLE = "restorer"
RESTORE_DB = "restore"
START_TIMEOUT_S = 120
STOP_TIMEOUT_S = 60
MYSQL_SYSTEM_SCHEMAS = ("mysql", "information_schema", "performance_schema", "sys")
# Reading back: catalog names resolve in pg_catalog first whatever the dump set for its database or role.
PG_EXPORT_OPTIONS = "-c search_path=pg_catalog,pg_temp"
_PSQL_ERROR = re.compile(
    rb"^psql:.*?:\d+: (ERROR|FATAL|error):"
)  # server errors, and refused backslash commands
_PG_RESTORE_ERROR = re.compile(rb"^pg_restore: error:")
_MYSQL_ERROR = re.compile(rb"^ERROR \d+")


class EngineError(RuntimeError):
    """The server could not start, or a step the engine runs itself failed; never the dump's own errors."""


@dataclass(frozen=True)
class Table:
    """One table to export: where it is, its columns and their declared types."""

    database: str
    schema: str
    name: str
    columns: list[str]
    types: list[str]
    partitioned: bool = False


@dataclass
class Restored:
    """What restoring found: how many statements failed."""

    failed: int = 0


def pg_bin(name: str) -> str:
    """A PostgreSQL program from the newest installed major version, else from PATH (never Debian's wrapper)."""
    root = Path("/usr/lib/postgresql")
    versions = (
        sorted((p for p in root.iterdir() if p.name.isdigit()), key=lambda p: int(p.name))
        if root.is_dir()
        else []
    )
    for version in reversed(versions):
        candidate = version / "bin" / name
        if candidate.is_file():
            return str(candidate)
    found = shutil.which(name)
    if found is None:
        raise EngineError(f"{name} is not installed")
    return found


def my_bin(name: str) -> str:
    """A MariaDB program by its full path (the server is in ``/usr/sbin``, the clients in ``/usr/bin``)."""
    found = shutil.which(name, path=os.pathsep.join([os.environ.get("PATH", ""), "/usr/sbin", "/usr/bin"]))
    if found is None:
        raise EngineError(f"{name} is not installed")
    return found


def _run(args: list[str], env: dict[str, str], what: str) -> str:
    done = subprocess.run(args, env=env, stdin=subprocess.DEVNULL, capture_output=True, check=False)  # noqa: S603
    if done.returncode != 0:
        raise EngineError(f"{what} failed with code {done.returncode}")
    return done.stdout.decode("utf-8")


def _count_errors(
    args: list[str],
    env: dict[str, str],
    pattern: re.Pattern[bytes],
    stdin: IO[bytes] | int = subprocess.DEVNULL,
) -> int:
    """Runs a client over the dump; counts the lines of its error output that report a failed statement."""
    with subprocess.Popen(  # noqa: S603
        args, env=env, stdin=stdin, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE
    ) as proc:
        if proc.stderr is None:  # pragma: no cover - PIPE always gives one
            raise EngineError("the client has no error output")
        return sum(1 for line in proc.stderr if pattern.match(line))


def _lines(args: list[str], env: dict[str, str]) -> Iterator[bytes]:
    """A client's output, line by line, streamed; an export that fails part-way raises."""
    with subprocess.Popen(  # noqa: S603
        args, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
    ) as proc:
        if proc.stdout is None:  # pragma: no cover - PIPE always gives one
            raise EngineError("the client has no output")
        yield from proc.stdout
        code = proc.wait()
    if code != 0:
        raise EngineError(f"exporting a table failed with code {code}")


# ===================================================================================================== PostgreSQL
@dataclass
class Postgres:
    """A PostgreSQL cluster in ``<work>/pg``, listening only on ``<work>/sock``."""

    work: Path
    shared_buffers_mb: int = 128
    env: dict[str, str] = field(default_factory=dict)

    @property
    def sock(self) -> Path:
        return self.work / "sock"

    def start(self) -> None:
        data = self.work / "pg"
        self.sock.mkdir(parents=True, exist_ok=True)
        self.env = {**os.environ, "PGHOST": str(self.sock), "PGUSER": "postgres", "PGCONNECT_TIMEOUT": "30"}
        for name in ("PGPASSWORD", "PGOPTIONS", "PGSERVICE", "PGSERVICEFILE", "PGDATABASE"):
            self.env.pop(name, None)
        initdb = [pg_bin("initdb"), "-D", str(data), "-U", "postgres", "--auth=trust", "-E", "UTF8"]
        _run([*initdb, "--locale=C.UTF-8", "-N"], self.env, "initdb")
        options = " ".join(
            [
                "-c listen_addresses=''",
                f"-c unix_socket_directories='{self.sock}'",
                "-c fsync=off -c full_page_writes=off -c synchronous_commit=off",
                f"-c shared_buffers={self.shared_buffers_mb}MB -c max_connections=8",
                "-c max_wal_size=2GB -c log_min_messages=fatal -c logging_collector=off",
                "-c max_worker_processes=2 -c max_parallel_workers=0",
            ]
        )
        log = str(self.work / "pg.log")
        start = [pg_bin("pg_ctl"), "-D", str(data), "-s", "-w", "-t", str(START_TIMEOUT_S), "-o", options]
        _run([*start, "-l", log, "start"], self.env, "starting PostgreSQL")
        self._admin(f"CREATE ROLE {RESTORE_ROLE} LOGIN CREATEDB")
        self._admin(f"CREATE DATABASE {RESTORE_DB} OWNER {RESTORE_ROLE}")

    def stop(self) -> None:
        if not self.env:
            return
        with contextlib.suppress(Exception):
            subprocess.run(  # noqa: S603
                [pg_bin("pg_ctl"), "-D", str(self.work / "pg"), "-s", "-m", "immediate", "stop"],
                env=self.env,
                capture_output=True,
                check=False,
                timeout=STOP_TIMEOUT_S,
            )

    def _admin(self, sql: str) -> None:
        """A statement as the superuser: only while starting, before the dump's first statement."""
        _run(
            [pg_bin("psql"), "-X", "-q", "-v", "ON_ERROR_STOP=1", "-d", "postgres", "-c", sql],
            self.env,
            "setup",
        )

    def _query(self, database: str, sql: str) -> str:
        """A catalog query as the restore role, ``search_path`` pinned to the catalog."""
        args = [
            pg_bin("psql"),
            "-X",
            "-q",
            "-A",
            "-t",
            "-v",
            "ON_ERROR_STOP=1",
            "-U",
            RESTORE_ROLE,
            "-d",
            database,
        ]
        return _run([*args, "-c", sql], {**self.env, "PGOPTIONS": PG_EXPORT_OPTIONS}, "a catalog query")

    def restore_plain(self, dump: Path, key: str) -> Restored:
        """A plain SQL dump through psql as the restore role; failed statements are counted and skipped. psql runs
        restricted under a key the dump cannot know, so no backslash command in it runs (``\\!`` shell, ``\\o``
        and ``\\copy`` files, ``\\connect``): CVE-2025-8714's fix, applied to every dump."""
        args = [pg_bin("psql"), "-X", "-q", "-v", "ON_ERROR_STOP=0", "-U", RESTORE_ROLE, "-d", RESTORE_DB]
        args += ["-c", f"\\restrict {key}", "-f", str(dump)]
        return Restored(_count_errors(args, self.env, _PSQL_ERROR))

    def restore_custom(self, dump: Path) -> Restored:
        """A ``pg_dump -Fc`` archive through pg_restore as the restore role, without owners or privileges."""
        args = [
            pg_bin("pg_restore"),
            "--no-owner",
            "--no-privileges",
            "--no-tablespaces",
            "--no-security-labels",
        ]
        args += ["--no-subscriptions", "--no-publications", "-U", RESTORE_ROLE, "-d", RESTORE_DB, str(dump)]
        return Restored(_count_errors(args, self.env, _PG_RESTORE_ERROR))

    def tables(self) -> list[Table]:
        """Every table, in every database the dump made, ordered by database, schema and name. A partitioned
        table is exported whole, its partitions not again."""
        databases = json.loads(
            self._query(
                "postgres",
                "SELECT coalesce(json_agg(datname ORDER BY datname), '[]') FROM pg_database "
                "WHERE datallowconn AND NOT datistemplate AND datname <> 'postgres'",
            )
        )
        found: list[Table] = []
        for database in databases:
            rows = json.loads(
                self._query(
                    database,
                    "SELECT coalesce(json_agg(json_build_object("
                    "'schema', n.nspname, 'name', c.relname, 'partitioned', c.relkind = 'p', "
                    "'columns', (SELECT coalesce(json_agg(a.attname ORDER BY a.attnum), '[]') FROM pg_attribute a "
                    "  WHERE a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped), "
                    "'types', (SELECT coalesce(json_agg(format_type(a.atttypid, a.atttypmod) ORDER BY a.attnum), "
                    "  '[]') FROM pg_attribute a WHERE a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped)"
                    ") ORDER BY n.nspname, c.relname), '[]') "
                    "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                    "WHERE c.relkind IN ('r', 'p') AND NOT c.relispartition "
                    "AND n.nspname NOT IN ('pg_catalog', 'information_schema') "
                    "AND n.nspname NOT LIKE 'pg\\_toast%' AND n.nspname NOT LIKE 'pg\\_temp%'",
                )
            )
            found += [
                Table(database, r["schema"], r["name"], r["columns"], r["types"], r["partitioned"])
                for r in rows
            ]
        return found

    def rows(self, table: Table) -> Iterator[list[str | None]]:
        """The table's rows in COPY text format (the server's own rendering of each value), streamed."""
        target = f"{_pg_ident(table.schema)}.{_pg_ident(table.name)}"
        source = f"(SELECT * FROM {target})" if table.partitioned else target
        args = [pg_bin("psql"), "-X", "-q", "-v", "ON_ERROR_STOP=1", "-U", RESTORE_ROLE, "-d", table.database]
        env = {**self.env, "PGOPTIONS": PG_EXPORT_OPTIONS}
        for line in _lines([*args, "-c", f"COPY {source} TO STDOUT"], env):
            yield copy_text_row(line)


def _pg_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


_COPY_ESCAPES = {
    ord("b"): "\b",
    ord("f"): "\f",
    ord("n"): "\n",
    ord("r"): "\r",
    ord("t"): "\t",
    ord("v"): "\v",
}
_COPY_ESCAPE = re.compile(rb"\\(x[0-9A-Fa-f]{1,2}|[0-7]{1,3}|.)", re.DOTALL)


def _copy_unescape(match: re.Match[bytes]) -> bytes:
    code = match.group(1)
    if code[:1] == b"x" and len(code) > 1:
        return bytes([int(code[1:], 16)])
    if code[:1].isdigit():
        return bytes([int(code, 8) & 0xFF])
    mapped = _COPY_ESCAPES.get(code[0])
    return mapped.encode() if mapped else code


def copy_text_row(line: bytes) -> list[str | None]:
    """One line of ``COPY ... TO STDOUT`` text format: tab-separated, ``\\N`` for null, backslash escapes. A tab
    or newline inside a value is always escaped, so splitting on them is safe."""
    if line.endswith(b"\n"):
        line = line[:-1]
    values: list[str | None] = []
    for raw in line.split(b"\t"):
        if raw == b"\\N":
            values.append(None)
        elif b"\\" in raw:
            values.append(_COPY_ESCAPE.sub(_copy_unescape, raw).decode("utf-8", "replace"))
        else:
            values.append(raw.decode("utf-8", "replace"))
    return values


# ======================================================================================================== MariaDB
_BINARY_TYPES = frozenset({"binary", "varbinary", "tinyblob", "blob", "mediumblob", "longblob"})
_SPATIAL_TYPES = frozenset(
    {
        "geometry",
        "point",
        "linestring",
        "polygon",
        "multipoint",
        "multilinestring",
        "multipolygon",
        "geometrycollection",
    }
)
# What the restore user may do on every database the dump makes: no FILE, PROCESS, SUPER, RELOAD, SHUTDOWN, GRANT,
# CREATE USER or EVENT. ``*.*`` covers the system schema too, but no superuser session runs anything once the
# dump's first statement is in, so whatever the dump writes there is never acted on.
MARIADB_PRIVILEGES = (
    "SELECT, INSERT, UPDATE, DELETE, CREATE, DROP, INDEX, ALTER, CREATE TEMPORARY TABLES, LOCK TABLES, "
    "EXECUTE, CREATE VIEW, SHOW VIEW, CREATE ROUTINE, ALTER ROUTINE, TRIGGER, REFERENCES"
)


@dataclass
class MariaDB:
    """A MariaDB server in ``<work>/my``, listening only on ``<work>/sock/my.sock``."""

    work: Path
    buffer_pool_mb: int = 128
    env: dict[str, str] = field(default_factory=dict)
    _proc: subprocess.Popen[bytes] | None = None

    @property
    def sock(self) -> Path:
        return self.work / "sock" / "my.sock"

    def start(self) -> None:
        data, tmp = self.work / "my", self.work / "mytmp"
        self.sock.parent.mkdir(parents=True, exist_ok=True)
        tmp.mkdir(parents=True, exist_ok=True)
        self.env = {**os.environ, "MALLOC_ARENA_MAX": "2"}
        for name in ("MYSQL_PWD", "MYSQL_HOST", "MYSQL_TCP_PORT", "MYSQL_UNIX_PORT"):
            self.env.pop(name, None)
        install = [my_bin("mariadb-install-db"), "--no-defaults", f"--datadir={data}", "--skip-test-db"]
        _run([*install, "--auth-root-authentication-method=normal"], self.env, "mariadb-install-db")
        self._proc = subprocess.Popen(  # noqa: S603
            [
                my_bin("mariadbd"),
                "--no-defaults",
                f"--datadir={data}",
                f"--socket={self.sock}",
                "--skip-networking",
                f"--secure-file-priv={tmp}",
                f"--tmpdir={tmp}",
                f"--pid-file={self.work / 'my.pid'}",
                f"--log-error={self.work / 'my.err'}",
                f"--innodb-buffer-pool-size={self.buffer_pool_mb}M",
                "--innodb-flush-log-at-trx-commit=0",
                "--innodb-doublewrite=0",
                "--skip-log-bin",
                "--event-scheduler=OFF",
                "--local-infile=0",
                "--max-allowed-packet=1G",
                "--sql-mode=STRICT_TRANS_TABLES,ERROR_FOR_DIVISION_BY_ZERO",
            ],
            env=self.env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        deadline = time.monotonic() + START_TIMEOUT_S
        while not self._ready():
            if self._proc.poll() is not None or time.monotonic() > deadline:
                raise EngineError("MariaDB did not start")
            time.sleep(0.2)
        self._query(
            f"CREATE DATABASE `{RESTORE_DB}`; CREATE USER '{RESTORE_ROLE}'@'localhost'; "
            f"GRANT {MARIADB_PRIVILEGES} ON *.* TO '{RESTORE_ROLE}'@'localhost'",
            user="root",
        )

    def _ready(self) -> bool:
        if not self.sock.exists():
            return False
        ping = [my_bin("mariadb-admin"), "--no-defaults", f"--socket={self.sock}", "-u", "root", "ping"]
        return subprocess.run(ping, env=self.env, capture_output=True, check=False).returncode == 0  # noqa: S603

    def stop(self) -> None:
        if self._proc is None:
            return
        with contextlib.suppress(Exception):
            subprocess.run(  # noqa: S603
                [my_bin("mariadb-admin"), "--no-defaults", f"--socket={self.sock}", "-u", "root", "shutdown"],
                env=self.env,
                capture_output=True,
                check=False,
                timeout=STOP_TIMEOUT_S,
            )
        with contextlib.suppress(Exception):
            self._proc.wait(timeout=STOP_TIMEOUT_S)
        if self._proc.poll() is None:
            self._proc.kill()
            self._proc.wait()

    def _client(self, *extra: str, user: str = RESTORE_ROLE) -> list[str]:
        socket = f"--socket={self.sock}"
        return [
            my_bin("mariadb"),
            "--no-defaults",
            socket,
            "-u",
            user,
            "--local-infile=0",
            "--max-allowed-packet=1G",
            *extra,
        ]

    def _query(self, sql: str, *, user: str = RESTORE_ROLE) -> str:
        args = self._client("--batch", "--raw", "--skip-column-names", user=user)
        return _run([*args, "-e", sql], self.env, "a catalog query")

    def restore(self, dump: Path) -> Restored:
        """The dump through the client as the restore user: ``--force`` goes on after a failed statement,
        ``--binary-mode`` turns off client commands (``system``, ``\\!``, ``source``) and keeps bytes as they
        are."""
        args = [*self._client("--force", "--binary-mode", "--comments"), RESTORE_DB]
        with dump.open("rb") as fh:
            return Restored(_count_errors(args, self.env, _MYSQL_ERROR, fh))

    def tables(self) -> list[Table]:
        """Every base table outside the system schemas, ordered by database and name."""
        system = ", ".join(f"'{s}'" for s in MYSQL_SYSTEM_SCHEMAS)
        text = self._query(
            "SELECT JSON_ARRAYAGG(JSON_OBJECT('schema', t.table_schema, 'name', t.table_name, "
            "'columns', (SELECT JSON_ARRAYAGG(c.column_name ORDER BY c.ordinal_position) "
            "  FROM information_schema.columns c "
            "  WHERE c.table_schema = t.table_schema AND c.table_name = t.table_name), "
            "'types', (SELECT JSON_ARRAYAGG(c.column_type ORDER BY c.ordinal_position) "
            "  FROM information_schema.columns c "
            "  WHERE c.table_schema = t.table_schema AND c.table_name = t.table_name)) "
            "ORDER BY t.table_schema, t.table_name) "
            f"FROM information_schema.tables t WHERE t.table_type = 'BASE TABLE' AND t.table_schema NOT IN ({system})"
        ).strip()
        rows = json.loads(text) if text and text != "NULL" else []
        return [
            Table(r["schema"], r["schema"], r["name"], r["columns"] or [], r["types"] or []) for r in rows
        ]

    def rows(self, table: Table) -> Iterator[list[str | None]]:
        """Every value as hex of its text (binary values as hex of their bytes, shown ``0x…``), streamed through the
        client: hex never holds a tab, a newline or the word NULL, so the client's plain output is unambiguous."""
        selects, binary = [], []
        for name, declared in zip(table.columns, table.types, strict=True):
            base = declared.split("(", 1)[0].split(" ", 1)[0].lower()
            column = _my_ident(name)
            if base in _BINARY_TYPES:
                selects.append(f"HEX({column})")
            elif base == "bit":
                selects.append(f"HEX(CONVERT({column} + 0 USING utf8mb4))")
            elif base in _SPATIAL_TYPES:
                selects.append(f"HEX(CONVERT(ST_AsText({column}) USING utf8mb4))")
            else:
                selects.append(f"HEX(CONVERT({column} USING utf8mb4))")
            binary.append(base in _BINARY_TYPES)
        sql = f"SELECT {', '.join(selects)} FROM {_my_ident(table.schema)}.{_my_ident(table.name)}"
        args = self._client("--batch", "--raw", "--skip-column-names", "--quick")
        for line in _lines([*args, "-e", sql], self.env):
            yield hex_row(line, binary)


def _my_ident(name: str) -> str:
    return "`" + name.replace("`", "``") + "`"


def hex_row(line: bytes, binary: list[bool]) -> list[str | None]:
    """One line of hex values from the client: ``NULL`` for null, else the hex of the text (or of the bytes)."""
    if line.endswith(b"\n"):
        line = line[:-1]
    values: list[str | None] = []
    for raw, is_binary in zip(line.split(b"\t"), binary, strict=False):
        if raw == b"NULL":
            values.append(None)
        elif is_binary:
            values.append("0x" + raw.decode("ascii"))
        else:
            values.append(bytes.fromhex(raw.decode("ascii")).decode("utf-8", "replace"))
    return values

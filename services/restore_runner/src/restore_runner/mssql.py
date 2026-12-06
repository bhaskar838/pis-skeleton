"""SQL Server backups, restored into a throw-away SQL Server 2025 Express (P1-T5b, SPEC §5.7, ADR-0035).

The parsing half of ``mssql``: ``parse_worker.formats.restore.MssqlRoute`` sends ``.bak`` and ``.bacpac`` files to
the ``restore-mssql`` queue, whose workers hand them to the SQL Server restore sandbox, which registers this parser.

1. **Start.** A fresh SQL Server 2025 Express (``MSSQL_PID=Express``, plan D5) starts inside the job, listening on
   127.0.0.1 only, its system databases on the container's tmpfs. ``sa`` creates the login ``restorer``
   (``dbcreator``, nothing else) before anything of the file is read, and hands it the restored database after.
2. **Check.** ``RESTORE HEADERONLY`` picks the newest full database backup in the file; an encrypted backup, or a
   file with no full backup, stops there. ``RESTORE FILELISTONLY`` lists the database's files: more than 50 GB of
   data files (Express's limit), or more than the scratch disk holds, is ``DATABASE_TOO_LARGE``, which the concierge
   queue hears of. A ``.bacpac``'s table data is measured in its ZIP directory before the server starts.
3. **Restore.** As ``restorer``: ``RESTORE DATABASE`` with every file moved into the job directory, or SqlPackage's
   ``Import`` for a ``.bacpac``. Failures are told apart by SQL Server's error numbers; messages are never quoted.
4. **Export.** ``sa`` makes ``restorer`` the database's owner with ``ALTER AUTHORIZATION`` run from ``master``, which
   fires nothing in the restored database. Everything after runs as ``restorer``: row-level security policies are
   turned off (they would hide rows), and every user table becomes a dataset, with the server's own text for each
   value (plan D8), floats in their shortest exact form and declared types as Bronze metadata. Computed columns that
   are not persisted are not read: they hold no data, and reading them would run the backup's own functions.
5. **Stop.** The server stops when the last table is read; the container restarts after every job (ADR-0034).
"""

from __future__ import annotations

import contextlib
import os
import re
import secrets
import shutil
import struct
import subprocess
import sys
import time
import zipfile
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pyodbc

from parse_worker.contracts import (
    CORRUPT_FILE,
    DATABASE_TOO_LARGE,
    ENCRYPTED_FILE,
    NO_TABLES_FOUND,
    RESTORE_MSSQL_TASK_QUEUE,
    UNSUPPORTED_FORMAT,
    SniffResult,
)
from parse_worker.formats.base import (
    ExtractedTable,
    LocatorValue,
    ParseError,
    ParseSource,
    TableMeta,
    record_batches,
    row_locator,
)
from parse_worker.formats.restore import MSSQL, MSSQL_FORMATS
from restore_runner.engines import RESTORE_DB, RESTORE_ROLE, EngineError

SQLSERVR = "/opt/mssql/bin/sqlservr"
SQLPACKAGE = "/opt/sqlpackage/sqlpackage"
DRIVER = "ODBC Driver 18 for SQL Server"
HOST = "127.0.0.1"
PORT = 1433
MIB = 1024 * 1024
GIB = 1024 * MIB
EXPRESS_MAX_DATA_MB = 51_200  # SQL Server 2025 Express: 50 GB of data files per database
DISK_MARGIN = GIB  # left free on the scratch volume beside what a restore writes
SERVER_MEMORY_MB = 2048  # the server's own cap; Express's buffer pool stops at 1,410 MB anyway
SQLPACKAGE_HEAP = (
    "0x80000000"  # 2 GB: .NET reserves address space by its heap limit, under the job's RLIMIT_AS
)
START_TIMEOUT_S = 180
STOP_TIMEOUT_S = 60
LOGIN_TIMEOUT_S = 10
FETCH = 5_000
ENGINE_DIR = "db"
FULL_DATABASE = 1  # RESTORE HEADERONLY's BackupType for a full database backup
BACPAC = "bacpac"
DEFAULT_SCHEMA = "dbo"

# Told apart by SQL Server's error numbers (the messages quote the backup's own names, so they are never kept).
TOO_LARGE_ERRORS = frozenset(
    {1101, 1105, 1827, 3257, 5149, 9002}
)  # the licensed size limit; the disk is full
ENCRYPTED_ERRORS = frozenset({3279, 33111})  # a media password; a TDE certificate this server lacks
NEWER_ERRORS = frozenset({3169})  # made by a newer SQL Server
STRIPED_ERRORS = frozenset({3132})  # one file of a backup striped across several
EDITION_ERRORS = frozenset({905, 909, 932, 1844, 5591})  # a feature Express on Linux lacks (FILESTREAM, ...)
TERMINATING = 3013  # "RESTORE DATABASE is terminating abnormally": follows the error that says why
_ERROR_NUMBER = re.compile(r"\((\d{3,6})\)")
_SQLPACKAGE_ERROR = re.compile(rb"\bMsg (\d{3,6}), Level")

CREATE_RESTORER = (
    "IF SUSER_ID(N'{role}') IS NULL "
    "CREATE LOGIN {login} WITH PASSWORD = {password}, CHECK_POLICY = OFF, CHECK_EXPIRATION = OFF; "
    "ALTER SERVER ROLE [dbcreator] ADD MEMBER {login};"
)
# Every user table and its columns. Graph tables' internal columns and sparse column sets are left out (the sparse
# columns themselves are read); sys.* always names the catalog, whatever the backup defines.
CATALOG = """
SELECT s.name, t.name, t.object_id, c.name, COALESCE(bt.name, ut.name), ut.name, SCHEMA_NAME(ut.schema_id),
       ut.is_assembly_type, c.max_length, c.precision, c.scale, c.is_computed, COALESCE(cc.is_persisted, 0)
FROM sys.tables AS t
JOIN sys.schemas AS s ON s.schema_id = t.schema_id
JOIN sys.columns AS c ON c.object_id = t.object_id
JOIN sys.types AS ut ON ut.user_type_id = c.user_type_id
LEFT JOIN sys.types AS bt ON bt.user_type_id = c.system_type_id AND bt.user_type_id = bt.system_type_id
LEFT JOIN sys.computed_columns AS cc ON cc.object_id = c.object_id AND cc.column_id = c.column_id
WHERE t.is_ms_shipped = 0 AND t.is_external = 0 AND t.is_filetable = 0
  AND c.graph_type IS NULL AND c.is_column_set = 0
ORDER BY s.name, t.name, t.object_id, c.column_id
"""
SQL_VARIANT = (
    "CASE SQL_VARIANT_PROPERTY({c}, 'BaseType') "
    "WHEN 'binary' THEN N'0x' + CONVERT(nvarchar(max), CONVERT(varbinary(max), {c}), 2) "
    "WHEN 'varbinary' THEN N'0x' + CONVERT(nvarchar(max), CONVERT(varbinary(max), {c}), 2) "
    "WHEN 'date' THEN CONVERT(nvarchar(max), CONVERT(date, {c}), 23) "
    "WHEN 'datetime' THEN CONVERT(nvarchar(max), CONVERT(datetime2, {c}), 126) "
    "WHEN 'smalldatetime' THEN CONVERT(nvarchar(max), CONVERT(datetime2, {c}), 126) "
    "WHEN 'datetime2' THEN CONVERT(nvarchar(max), CONVERT(datetime2, {c}), 126) "
    "WHEN 'datetimeoffset' THEN CONVERT(nvarchar(max), CONVERT(datetimeoffset, {c}), 126) "
    "WHEN 'float' THEN CONVERT(nvarchar(max), CONVERT(float, {c}), 3) "
    "WHEN 'real' THEN CONVERT(nvarchar(max), CONVERT(float, {c}), 3) "
    "WHEN 'money' THEN CONVERT(nvarchar(max), CONVERT(money, {c}), 2) "
    "WHEN 'smallmoney' THEN CONVERT(nvarchar(max), CONVERT(money, {c}), 2) "
    "ELSE CONVERT(nvarchar(max), {c}) END"
)


# ======================================================================================================= helpers
def new_password() -> str:
    """A login's password for this job only: random, and always upper and lower case, a digit and a symbol."""
    return secrets.token_urlsafe(24) + "aA1-"


def quote_name(name: str) -> str:
    """A T-SQL identifier, bracketed: ``we]ird`` → ``[we]]ird]``."""
    return "[" + name.replace("]", "]]") + "]"


def quote_str(text: str) -> str:
    """A T-SQL Unicode string literal."""
    return "N'" + text.replace("'", "''") + "'"


def odbc(user: str, password: str, database: str = "master") -> str:
    """A connection over loopback to this job's server; never encrypted (nothing else can reach it)."""
    if any(ch in password for ch in "{};"):
        raise ValueError("unexpected character in a generated password")
    return (
        f"DRIVER={{{DRIVER}}};SERVER={HOST},{PORT};DATABASE={database};UID={user};PWD={{{password}}};"
        "Encrypt=no;TrustServerCertificate=yes;APP=dcs-restore"
    )


def size_text(size: int) -> str:
    return f"{size / GIB:,.1f} GB"


def file_size_limit() -> int | None:
    """The largest file this process may write (the sandbox's RLIMIT_FSIZE), or None."""
    if sys.platform == "linux":
        import resource

        soft, _ = resource.getrlimit(resource.RLIMIT_FSIZE)
        return None if soft == resource.RLIM_INFINITY else soft
    else:
        return None


def fetch_dicts(cursor: pyodbc.Cursor) -> list[dict[str, Any]]:
    if cursor.description is None:
        return []
    names = [d[0] for d in cursor.description]
    return [dict(zip(names, row, strict=True)) for row in cursor.fetchall()]


def float_text(value: float, *, single: bool = False) -> str:
    """The shortest text that reads back as exactly this value (as a 4-byte ``real`` when ``single``):
    ``0.1``, ``123456789``, ``1e+20``."""
    if single:
        exact = struct.unpack("f", struct.pack("f", value))[0]
        text = next(
            t
            for t in (f"{value:.{digits}g}" for digits in range(1, 10))
            if struct.unpack("f", struct.pack("f", float(t)))[0] == exact
        )
    else:
        text = repr(value)
    return text[:-2] if text.endswith(".0") else text


# =================================================================================================== backup sets
def pick_backup_set(headers: list[dict[str, Any]]) -> dict[str, Any]:
    """The newest full database backup in the file (one file can hold several backup sets, appended)."""
    if not headers:
        raise ParseError(CORRUPT_FILE, "the file holds no backup set")
    full = [h for h in headers if h.get("BackupType") == FULL_DATABASE]
    if not full:
        raise ParseError(
            UNSUPPORTED_FORMAT,
            "a transaction log or differential backup: only a full database backup can be restored on its own",
        )
    chosen = max(full, key=lambda h: int(h.get("Position") or 0))
    if chosen.get("EncryptorType") or chosen.get("KeyAlgorithm"):
        raise ParseError(
            ENCRYPTED_FILE, "an encrypted backup: it needs the certificate it was encrypted with"
        )
    return chosen


def check_files(files: list[dict[str, Any]], free_bytes: int, file_limit: int | None) -> None:
    """Refuses a database Express cannot hold, or the scratch disk cannot (``RESTORE FILELISTONLY`` sizes)."""
    sizes = [(str(f.get("Type") or ""), int(f.get("Size") or 0)) for f in files]
    data = sum(size for kind, size in sizes if kind == "D")
    if data > EXPRESS_MAX_DATA_MB * MIB:
        raise ParseError(
            DATABASE_TOO_LARGE,
            f"the database's data files take {size_text(data)}; SQL Server Express restores databases of up to "
            "50 GB",
        )
    total = sum(size for _, size in sizes)
    if total + DISK_MARGIN > free_bytes:
        raise ParseError(
            DATABASE_TOO_LARGE,
            f"restoring the database takes {size_text(total)} of disk; the restore sandbox has "
            f"{size_text(free_bytes)} free",
        )
    biggest = max((size for _, size in sizes), default=0)
    if file_limit is not None and biggest > file_limit:
        raise ParseError(
            DATABASE_TOO_LARGE,
            f"one of the database's files takes {size_text(biggest)}; the restore sandbox writes files of up to "
            f"{size_text(file_limit)}",
        )


def restore_statement(backup: Path, position: int, files: list[dict[str, Any]], target: Path) -> str:
    """``RESTORE DATABASE [restore]`` with every file of the backup moved into ``target`` under our own names."""
    moves = []
    for n, f in enumerate(files, start=1):
        suffix = {"D": ".mdf" if n == 1 else ".ndf", "L": ".ldf"}.get(str(f.get("Type")), "")
        moves.append(
            f"MOVE {quote_str(str(f['LogicalName']))} TO {quote_str(str(target / f'file{n}{suffix}'))}"
        )
    return (
        f"RESTORE DATABASE {quote_name(RESTORE_DB)} FROM DISK = {quote_str(str(backup))} "
        f"WITH FILE = {int(position)}, {', '.join(moves)}, RECOVERY"
    )


def error_numbers(exc: pyodbc.Error) -> list[int]:
    """SQL Server's error numbers in a driver error, in order (``... (3169) (SQLExecDirectW)``)."""
    return [int(n) for n in _ERROR_NUMBER.findall(" ".join(str(a) for a in exc.args))]


def restore_error(numbers: Sequence[int], *, default: str = CORRUPT_FILE) -> ParseError:
    """Why a restore failed, from SQL Server's error numbers alone."""
    found = set(numbers)
    first = next((n for n in numbers if n != TERMINATING), None)
    if found & TOO_LARGE_ERRORS:
        return ParseError(
            DATABASE_TOO_LARGE,
            "the database does not fit: SQL Server Express restores databases of up to 50 GB",
        )
    if found & ENCRYPTED_ERRORS:
        return ParseError(
            ENCRYPTED_FILE,
            "the backup is encrypted (a database encryption certificate or a media password it needs)",
        )
    if found & NEWER_ERRORS:
        return ParseError(UNSUPPORTED_FORMAT, "the backup was made by a newer SQL Server than 2025")
    if found & STRIPED_ERRORS:
        return ParseError(
            UNSUPPORTED_FORMAT,
            "one file of a backup striped across several files: they are restored together",
        )
    if found & EDITION_ERRORS:
        return ParseError(
            UNSUPPORTED_FORMAT,
            "the database uses a feature SQL Server Express on Linux lacks (FILESTREAM, ...)",
        )
    return ParseError(
        default,
        f"SQL Server could not restore the database (error {first})" if first else "the restore failed",
    )


def bacpac_data_bytes(path: Path) -> int:
    """A ``.bacpac``'s table data, uncompressed, from its ZIP directory (``Data/<schema>.<table>/*.BCP``)."""
    try:
        with zipfile.ZipFile(path) as package:
            entries = package.infolist()
    except (zipfile.BadZipFile, OSError):
        raise ParseError(CORRUPT_FILE, "the .bacpac is not a readable ZIP file") from None
    if not any(e.filename.lower() == "model.xml" for e in entries):  # the sniffer's test, case and all
        raise ParseError(CORRUPT_FILE, "the file is not a .bacpac: it has no model.xml")
    return sum(e.file_size for e in entries if e.filename.lower().startswith("data/"))


def check_bacpac(data: int, free_bytes: int) -> None:
    if data > EXPRESS_MAX_DATA_MB * MIB:
        raise ParseError(
            DATABASE_TOO_LARGE,
            f"the .bacpac holds {size_text(data)} of table data; SQL Server Express restores databases of up to "
            "50 GB",
        )
    if 2 * data + DISK_MARGIN > free_bytes:  # the package and the database it becomes, with its log
        raise ParseError(
            DATABASE_TOO_LARGE,
            f"importing the .bacpac takes about {size_text(2 * data)} of disk; the restore sandbox has "
            f"{size_text(free_bytes)} free",
        )


# ======================================================================================================== tables
@dataclass(frozen=True)
class Column:
    name: str
    base: str  # the system type it is stored as (``nvarchar``, ``float``, ``geography``)
    declared: str  # its declared type with length or precision (Bronze metadata)
    clr: bool = False  # a CLR type the backup brought (read as its bytes)


@dataclass(frozen=True)
class MsTable:
    schema: str
    name: str
    columns: list[Column]
    skipped: int = 0  # computed columns that are not persisted


def declared_type(base: str, max_length: int, precision: int, scale: int) -> str:
    if base in ("varchar", "char", "varbinary", "binary"):
        return f"{base}(max)" if max_length == -1 else f"{base}({max_length})"
    if base in ("nvarchar", "nchar"):
        return f"{base}(max)" if max_length == -1 else f"{base}({max_length // 2})"
    if base in ("decimal", "numeric"):
        return f"{base}({precision},{scale})"
    if base in ("datetime2", "time", "datetimeoffset"):
        return f"{base}({scale})"
    return base


def build_tables(rows: Sequence[Sequence[Any]]) -> list[MsTable]:
    """``CATALOG`` rows → tables, in schema and name order."""
    found: dict[int, tuple[str, str, list[Column], list[int]]] = {}
    for row in rows:
        schema, table, object_id, name, base, user, type_schema, assembly, length, precision, scale = row[:11]
        computed, kept = row[11:13]
        entry = found.setdefault(object_id, (schema, table, [], [0]))
        if computed and not kept:
            entry[3][0] += 1
            continue
        clr = bool(assembly) and type_schema != "sys"
        declared = f"{type_schema}.{user}" if clr else declared_type(base, length, precision, scale)
        entry[2].append(Column(name, base, declared, clr))
    return [MsTable(schema, table, columns, skipped[0]) for schema, table, columns, skipped in found.values()]


def value_expr(col: Column) -> str:
    """The column as the server's own text (plan D8); floats come back as numbers, formatted by ``float_text``."""
    c = quote_name(col.name)
    base = col.base
    if col.clr or base in (
        "binary",
        "varbinary",
        "image",
        "timestamp",
    ):  # 0x… even when empty (style 1 gives '')
        return f"N'0x' + CONVERT(nvarchar(max), CONVERT(varbinary(max), {c}), 2)"
    if base in ("float", "real"):
        return c
    if base in ("geography", "geometry"):
        return f"{c}.AsTextZM()"
    if base == "hierarchyid":
        return f"{c}.ToString()"
    if base in ("money", "smallmoney"):
        return f"CONVERT(nvarchar(max), {c}, 2)"
    if base == "date":
        return f"CONVERT(nvarchar(max), {c}, 23)"
    if base in ("datetime", "smalldatetime", "datetime2", "datetimeoffset"):
        return f"CONVERT(nvarchar(max), {c}, 126)"
    if base == "sql_variant":
        return SQL_VARIANT.format(c=c)
    return f"CONVERT(nvarchar(max), {c})"


def select_statement(table: MsTable) -> str:
    columns = ", ".join(value_expr(col) for col in table.columns)
    return f"SELECT {columns} FROM {quote_name(table.schema)}.{quote_name(table.name)}"


def mssql_table_names(tables: list[MsTable]) -> list[str]:
    """``customers`` in ``dbo``; ``sales.orders`` in any other schema."""
    return [t.name if t.schema == DEFAULT_SCHEMA else f"{t.schema}.{t.name}" for t in tables]


def skipped_warning(skipped: int) -> str:
    return (
        f"{skipped:,} computed column(s) not read: SQL Server works their values out from other columns each time "
        "they are queried"
    )


def policies_warning(stuck: int) -> str:
    return f"{stuck:,} row-level security policy(ies) could not be turned off: rows they hide are missing"


# ======================================================================================================== server
@dataclass
class SqlServer:
    """SQL Server 2025 Express for one job: system databases on the container's tmpfs (``/var/opt/mssql``), the
    restored database's files in ``<work>/files``, TCP on 127.0.0.1 only."""

    work: Path
    sa_password: str = field(default_factory=new_password, repr=False)
    password: str = field(default_factory=new_password, repr=False)
    proc: subprocess.Popen[bytes] | None = None

    @property
    def files(self) -> Path:
        return self.work / "files"

    @contextlib.contextmanager
    def session(self, user: str, password: str, database: str = "master") -> Iterator[pyodbc.Connection]:
        conn = pyodbc.connect(odbc(user, password, database), autocommit=True, timeout=LOGIN_TIMEOUT_S)
        try:
            yield conn
        finally:
            conn.close()

    def start(self) -> None:
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": os.environ.get("HOME", str(self.work)),
            "TMPDIR": os.environ.get("TMPDIR", str(self.work)),
            "LANG": "C.UTF-8",
            "ACCEPT_EULA": "Y",  # this image runs SQL Server Express under Microsoft's licence (plan D5)
            "MSSQL_PID": "Express",  # free, production use allowed (D5); never Developer, whose licence forbids it
            "MSSQL_SA_PASSWORD": self.sa_password,
            "MSSQL_IP_ADDRESS": HOST,
            "MSSQL_TCP_PORT": str(PORT),
            "MSSQL_MEMORY_LIMIT_MB": str(SERVER_MEMORY_MB),
            "MSSQL_AGENT_ENABLED": "false",
        }
        self.files.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.proc = subprocess.Popen(  # noqa: S603 - a fixed program
            [SQLSERVR],
            env=env,
            cwd=self.work,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        deadline = time.monotonic() + START_TIMEOUT_S
        statement = CREATE_RESTORER.format(
            role=RESTORE_ROLE, login=quote_name(RESTORE_ROLE), password=quote_str(self.password)
        )
        while True:
            code = self.proc.poll()
            if code is not None:
                raise EngineError(f"SQL Server stopped while starting (code {code})")
            try:
                with self.session("sa", self.sa_password) as conn:
                    conn.execute(statement)
                return
            except pyodbc.Error:
                if time.monotonic() > deadline:
                    raise EngineError("SQL Server did not start in time") from None
                time.sleep(1)

    def stop(self) -> None:
        proc, self.proc = self.proc, None
        if proc is None or proc.poll() is not None:
            return
        proc.terminate()  # SQL Server shuts down on SIGTERM
        try:
            proc.wait(STOP_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()

    def restore_backup(self, backup: Path) -> None:
        """A ``.bak``: its newest full backup set, restored as ``restorer`` with every file in ``<work>/files``."""
        with self.session(RESTORE_ROLE, self.password) as conn:
            try:
                device = quote_str(str(backup))
                chosen = pick_backup_set(
                    fetch_dicts(conn.execute(f"RESTORE HEADERONLY FROM DISK = {device}"))
                )
                position = int(chosen["Position"])
                files = fetch_dicts(
                    conn.execute(f"RESTORE FILELISTONLY FROM DISK = {device} WITH FILE = {position}")
                )
                check_files(files, shutil.disk_usage(self.files).free, file_size_limit())
                cursor = conn.execute(restore_statement(backup, position, files, self.files))
                while cursor.nextset():  # RESTORE reports progress as result sets; it is done when they are
                    pass
            except pyodbc.Error as exc:
                raise restore_error(error_numbers(exc)) from None
        self._hand_over()

    def import_bacpac(self, bacpac: Path) -> None:
        """A ``.bacpac``: SqlPackage imports it as ``restorer``. Its sizes were checked before the server started."""
        package = self.work / "import.bacpac"  # SqlPackage goes by the file's extension
        os.link(bacpac, package)
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": os.environ.get("HOME", str(self.work)),
            "TMPDIR": os.environ.get("TMPDIR", str(self.work)),
            "LANG": "C.UTF-8",
            "DOTNET_GCHeapHardLimit": SQLPACKAGE_HEAP,
            "DOTNET_gcServer": "0",
            "DOTNET_CLI_TELEMETRY_OPTOUT": "1",
            "DOTNET_NOLOGO": "1",
        }
        log = self.work / "sqlpackage.log"
        with log.open("wb") as out:
            code = subprocess.run(  # noqa: S603 - a fixed program; the password is this job's, for a loopback server
                [
                    SQLPACKAGE,
                    "/Action:Import",
                    f"/SourceFile:{package}",
                    f"/TargetServerName:{HOST},{PORT}",
                    f"/TargetDatabaseName:{RESTORE_DB}",
                    f"/TargetUser:{RESTORE_ROLE}",
                    f"/TargetPassword:{self.password}",
                    "/TargetEncryptConnection:False",
                    "/TargetTrustServerCertificate:True",
                ],
                env=env,
                cwd=self.work,
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=subprocess.STDOUT,
                check=False,
            ).returncode
        if code != 0:
            numbers = [int(n) for n in _SQLPACKAGE_ERROR.findall(log.read_bytes())]
            raise (
                restore_error(numbers, default=UNSUPPORTED_FORMAT)
                if numbers
                else ParseError(
                    UNSUPPORTED_FORMAT,
                    f"SqlPackage could not import the .bacpac into SQL Server Express (code {code})",
                )
            )
        self._hand_over()

    def _hand_over(self) -> None:
        """``restorer`` becomes the restored database's owner (its ``dbo``). Run by ``sa`` from ``master``: no
        trigger or procedure of the restored database fires."""
        with self.session("sa", self.sa_password) as conn:
            state = conn.execute("SELECT state_desc FROM sys.databases WHERE name = ?", RESTORE_DB).fetchone()
            if state is None or state[0] != "ONLINE":
                raise ParseError(CORRUPT_FILE, "the restored database did not come online")
            conn.execute(
                f"ALTER AUTHORIZATION ON DATABASE::{quote_name(RESTORE_DB)} TO {quote_name(RESTORE_ROLE)}"
            )

    def open_up(self) -> int:
        """As ``restorer``: the database open to more than one session, row-level security policies off (they
        would hide rows from the export). Returns how many policies stay on."""
        with self.session(RESTORE_ROLE, self.password, RESTORE_DB) as conn:
            with contextlib.suppress(pyodbc.Error):
                conn.execute(
                    f"ALTER DATABASE {quote_name(RESTORE_DB)} SET MULTI_USER WITH ROLLBACK IMMEDIATE"
                )
            policies = conn.execute(
                "SELECT SCHEMA_NAME(schema_id), name FROM sys.security_policies WHERE is_enabled = 1"
            ).fetchall()
            stuck = 0
            for schema, name in policies:
                try:
                    conn.execute(
                        f"ALTER SECURITY POLICY {quote_name(schema)}.{quote_name(name)} WITH (STATE = OFF)"
                    )
                except pyodbc.Error:
                    stuck += 1
            return stuck

    def tables(self) -> list[MsTable]:
        with self.session(RESTORE_ROLE, self.password, RESTORE_DB) as conn:
            return build_tables(conn.execute(CATALOG).fetchall())

    def rows(self, table: MsTable) -> Iterator[list[str | None]]:
        floats = [
            (i, col.base == "real") for i, col in enumerate(table.columns) if col.base in ("float", "real")
        ]
        try:
            with self.session(RESTORE_ROLE, self.password, RESTORE_DB) as conn:
                cursor = conn.execute(select_statement(table))
                while batch := cursor.fetchmany(FETCH):
                    for row in batch:
                        values: list[Any] = list(row)
                        for i, single in floats:
                            if values[i] is not None:
                                values[i] = float_text(values[i], single=single)
                        yield values
        except pyodbc.Error as exc:
            numbers = error_numbers(exc)
            raise EngineError(
                f"reading a table failed (error {numbers[0] if numbers else 'unknown'})"
            ) from None


# ======================================================================================================== parser
@dataclass
class MssqlParser:
    """Restores a SQL Server backup in this sandbox and reads every table back (registered in the SQL Server
    restore sandbox only)."""

    name: str = MSSQL
    version: str = "1"
    formats: frozenset[str] = MSSQL_FORMATS
    queue: str = RESTORE_MSSQL_TASK_QUEUE

    def detect(self, sniff: SniffResult) -> float:
        return 0.9 if sniff.format in self.formats else 0.0

    def parse(self, source: ParseSource) -> Iterator[ExtractedTable]:
        work = source.path.parent / ENGINE_DIR
        work.mkdir(mode=0o700)
        bacpac = source.sniff.format == BACPAC
        if bacpac:  # before the server starts: a package too large is refused at once
            check_bacpac(bacpac_data_bytes(source.path), shutil.disk_usage(work).free)
        server = SqlServer(work)
        try:
            server.start()
            if bacpac:
                server.import_bacpac(source.path)
            else:
                server.restore_backup(source.path)
            stuck = server.open_up()
            tables = [t for t in server.tables() if t.columns]
            if not tables:
                raise ParseError(NO_TABLES_FOUND, "the database has no tables")
            for table, name in zip(tables, mssql_table_names(tables), strict=True):
                yield self._table(server, table, name, stuck)
        finally:
            server.stop()

    @staticmethod
    def _table(server: SqlServer, table: MsTable, name: str, stuck: int) -> ExtractedTable:
        locator: dict[str, LocatorValue] = {"schema": table.schema[:200], "table": table.name[:200]}
        warnings = []
        if table.skipped:
            warnings.append(skipped_warning(table.skipped))
        if stuck:
            warnings.append(policies_warning(stuck))
        meta = TableMeta.from_headers(
            name[:200],
            locator,
            [c.name for c in table.columns],
            warnings,
            [c.declared for c in table.columns],
        )

        def rows() -> Iterator[tuple[list[str | None], str]]:
            for n, values in enumerate(server.rows(table), start=1):
                yield values, row_locator(row=n)

        return ExtractedTable(meta, record_batches(meta.columns, rows()))

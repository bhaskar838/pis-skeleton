"""A real SQL Server for the connector's tests (P5-T1d, ADR-0186): Microsoft's own image, in a container, and the shop
it holds. Shared by the tests that take one to core and to the Bridge (``pythonpath`` in the root ``pyproject.toml``).

Microsoft has no server for ARM: there these tests are skipped, and CI's x86 job runs them. ``DCS_TEST_MSSQL``
(``host:port:password``, of ``sa``) names a server that already runs, wherever; its two databases are made afresh.

``dcs_shop`` has what an owner's database has after some years: keys of every awkward kind, names that need quoting,
date-times finer than the driver gives, types newer than the driver, columns nobody but the owner's programs can read, a
table with no key, and what SQL Server keeps beside them. ``dcs_traps`` holds what must not work, or break the rest."""

from __future__ import annotations

import os
import platform
import secrets
import tempfile
import time
from collections.abc import Iterator, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pyodbc
import pytest

from control_api.certificates_testing import Issued, authority, rsa_key
from dcs_connector_mssql.connector import DRIVER, braced
from dcs_connector_sdk.sql.connector import Target, Tls
from dcs_connector_sdk.types import ResolvedConfig

IMAGE = os.environ.get("DCS_TEST_MSSQL_IMAGE", "mcr.microsoft.com/mssql/server:2025-latest")
SHOP, TRAPS = "dcs_shop", "dcs_traps"
HYPHENS = [
    "co-op",
    "coop",
    "con",
    "cop",
    "a-b",
    "ab",
    "a b",
    "a_b",
    "a'b",
    "a.b",
    "ABC",
    "naive",
    "Z-1",
    "Z1",
]
AWKWARD = ["%s", "' OR '1'='1", 'a"b', "a\\", "a`b", "a;b", ":1", "?", "a  ", "naïve", "नमस्ते", "😀", "[x]"]
HOSTILE_KEYS = [*HYPHENS, *AWKWARD]

IN_THE_SHOP = [
    "CREATE SCHEMA sales",
    "CREATE TABLE sales.places (id int NOT NULL PRIMARY KEY, name nvarchar(40) NOT NULL)",
    "INSERT INTO sales.places VALUES (1, N'Pune'), (2, N'मुंबई')",
    """CREATE TABLE orders (id int NOT NULL PRIMARY KEY, amount decimal(14, 2) NOT NULL, note nvarchar(40),
         updated_at datetime2(7) NOT NULL, version rowversion)""",
    "CREATE INDEX orders_changed ON orders (updated_at)",
    """INSERT INTO orders (id, amount, note, updated_at) SELECT value, value * 10.5, CONCAT('note ', value),
         DATEADD(hour, value, CAST('2026-03-01' AS datetime2(7))) FROM GENERATE_SERIES(1, 25)""",
    """CREATE TABLE awkward (id int NOT NULL PRIMARY KEY, tiny tinyint, big bigint, exact_ decimal(38, 20), dues money,
         coin smallmoney, single real, twice float, flag bit, day date, old datetime, older smalldatetime,
         at datetime2(7), at_whole datetime2(7), at_ms datetime2(3), at_tz datetimeoffset(7), clock time(7),
         padded char(5), code varchar(20), words nvarchar(40), story nvarchar(max), first_ text, second_ ntext,
         raw_ varbinary(16), fixed binary(4), scan varbinary(max), picture image, page xml, guid uniqueidentifier,
         any_ sql_variant, tree hierarchyid, spot geography, shape geometry, doc json)""",
    """INSERT INTO awkward VALUES (1, 255, 9223372036854775807, 123456789012345678.01234567890123456789, 1234.56,
         0.1, 0.1, 0.1, 1, '0001-01-01', '2026-03-02T09:30:00.123', '2026-03-02T09:30:00',
         '2026-03-02T09:30:00.1234567', '2026-03-02T09:30:00', '2026-03-02T09:30:00.120',
         '2026-03-02T09:30:00.25+05:30', '09:30:00.0000001', 'ab', 'naïve', N'नम', N'it''s long', 'kept since 6.5',
         N'न', 0x00FF, 0x0102, 0x25504446, 0x89504E47, N'<a n="1">x</a>', '6F9619FF-8B86-D011-B42D-00C04FC964FF',
         CAST(12.50 AS decimal(9, 2)), CAST('/1/2/' AS hierarchyid), geography::Point(18.5, 73.8, 4326),
         geometry::Point(1, 2, 0), '{"a":1,"b":null}')""",
    "INSERT INTO awkward (id) VALUES (2)",
    """CREATE TABLE variants (id int NOT NULL PRIMARY KEY, v sql_variant)""",
    # one at a time: the values of one list are all made one type first
    *(
        f"INSERT INTO variants VALUES ({number}, {value})"
        for number, value in enumerate(
            (
                "CAST('2026-03-02T09:30:00.123' AS datetime)",
                "0x00FF",
                "N'नम'",
                "CAST(0.1 AS float)",
                "CAST('2026-03-02' AS date)",
                "CAST(1234.56 AS money)",
                "42",
                "CAST('2026-03-02T09:30:00.25+05:30' AS datetimeoffset(7))",
            ),
            start=1,
        )
    ),
    "CREATE TABLE [Order Lines] ([Line No] int NOT NULL PRIMARY KEY, [discount %] int, [we'ird?] varchar(9), "
    "[select] int, [brac]]ket] int)",
    "INSERT INTO [Order Lines] VALUES (1, 10, 'a', 1, 1), (2, 20, 'b', 2, 2), (3, 30, 'c', 3, 3)",
    """CREATE TABLE stages (at datetime2(7) NOT NULL, old datetime NOT NULL, [off] datetimeoffset(7) NOT NULL,
         clock time(7) NOT NULL, code char(3) NOT NULL, word nvarchar(9) NOT NULL, tag varbinary(4) NOT NULL,
         share_ float NOT NULL, guid uniqueidentifier NOT NULL, flag bit NOT NULL,
         CONSTRAINT stages_key PRIMARY KEY (at, old, [off], clock, code, word, tag, share_, guid, flag))""",
    """INSERT INTO stages SELECT * FROM
         (VALUES ('2026-03-02T09:30:00.1234567'), ('2026-03-02T09:30:00.1234568')) AS a (v) CROSS JOIN
         (VALUES ('2026-03-02T09:30:00.123'), ('2026-03-02T09:30:00.127')) AS b (v) CROSS JOIN
         (VALUES ('2026-03-02T09:30:00.1234567+05:30'), ('2026-03-02T04:00:00.1234568Z')) AS c (v) CROSS JOIN
         (VALUES ('00:00:00'), ('09:30:00.0000001')) AS d (v) CROSS JOIN
         (VALUES ('a'), ('ab')) AS e (v) CROSS JOIN (VALUES (N'न'), (N'z')) AS f (v) CROSS JOIN
         (VALUES (0x00), (0x00FF)) AS g (v) CROSS JOIN (VALUES (0.1), (1.5)) AS h (v) CROSS JOIN
         (VALUES ('6F9619FF-8B86-D011-B42D-00C04FC964FF'), ('00000000-0000-0000-0000-000000000001')) AS i (v)
         CROSS JOIN (VALUES (0), (1)) AS j (v)""",
    "CREATE TABLE zoned (at datetimeoffset(7) NOT NULL, old datetime NOT NULL, id int NOT NULL PRIMARY KEY)",
    """INSERT INTO zoned SELECT TODATETIMEOFFSET(DATEADD(minute, value, CAST('2026-03-02T09:30:00' AS datetime2(7))),
         CASE value % 2 WHEN 0 THEN '+05:30' ELSE '-08:00' END),
         DATEADD(minute, value, CAST('2026-03-02T09:30:00' AS datetime)), value FROM GENERATE_SERIES(1, 7)""",
    "CREATE TABLE codes (code varchar(40) COLLATE SQL_Latin1_General_CP1_CI_AS NOT NULL PRIMARY KEY)",
    "CREATE TABLE words (word nvarchar(40) COLLATE Latin1_General_100_CI_AS_SC NOT NULL PRIMARY KEY)",
    "CREATE TABLE logs (at datetime, what varchar(20))",
    "INSERT INTO logs VALUES ('2026-01-01', 'x'), ('2026-01-02', 'y'), (NULL, NULL), (NULL, NULL)",
    "CREATE UNIQUE INDEX logs_some ON logs (at) WHERE at IS NOT NULL",
    """CREATE TABLE line_items (id int NOT NULL PRIMARY KEY, order_id int REFERENCES orders (id),
         place_id int REFERENCES sales.places (id), twice AS (id * 2))""",
    "INSERT INTO line_items (id, order_id, place_id) VALUES (1, 1, 1), (2, 1, 2)",
    "CREATE TABLE people (email varchar(40) NOT NULL UNIQUE, name nvarchar(40))",
    "INSERT INTO people VALUES ('a@x', N'Asha')",
    "CREATE TABLE unsure (id int NOT NULL)",
    "CREATE UNIQUE INDEX not_yet ON unsure (id)",
    "ALTER INDEX not_yet ON unsure DISABLE",
    "INSERT INTO unsure VALUES (1), (1)",
    "CREATE TABLE long_ (id int NOT NULL PRIMARY KEY, story nvarchar(max), scan varbinary(max))",
    """INSERT INTO long_ VALUES (1, REPLICATE(CAST(N'न' AS nvarchar(max)), 9000),
         CAST(REPLICATE(CAST('x' AS varchar(max)), 9000) AS varbinary(max))), (2, N'short', 0x01)""",
    "CREATE VIEW big_orders AS SELECT id, amount FROM orders WHERE amount > 200",
    # what a newer server keeps beside an owner's columns, or in them
    """CREATE TABLE prices (id int NOT NULL PRIMARY KEY, price money NOT NULL,
         since datetime2 GENERATED ALWAYS AS ROW START HIDDEN NOT NULL,
         until datetime2 GENERATED ALWAYS AS ROW END HIDDEN NOT NULL, PERIOD FOR SYSTEM_TIME (since, until))
         WITH (SYSTEM_VERSIONING = ON (HISTORY_TABLE = dbo.prices_before))""",
    "INSERT INTO prices (id, price) VALUES (1, 10)",
    "CREATE TABLE friends (name nvarchar(20) NOT NULL) AS NODE",
    "INSERT INTO friends VALUES (N'Asha')",
    "CREATE TYPE phone FROM nvarchar(20)",
    "CREATE TABLE contacts (id int NOT NULL PRIMARY KEY, number phone, called sysname)",
    "INSERT INTO contacts VALUES (1, N'98 22', N'home')",
    "CREATE TABLE meanings (id int NOT NULL PRIMARY KEY, meaning vector(3))",
    "INSERT INTO meanings VALUES (1, '[1,2,3]')",
    """CREATE COLUMN MASTER KEY dcs_master WITH (KEY_STORE_PROVIDER_NAME = 'MSSQL_CERTIFICATE_STORE',
         KEY_PATH = 'CurrentUser/My/0000000000000000000000000000000000000000')""",
    """CREATE COLUMN ENCRYPTION KEY dcs_column WITH VALUES (COLUMN_MASTER_KEY = dcs_master,
         ALGORITHM = 'RSA_OAEP', ENCRYPTED_VALUE = 0x01700000016C006F00630061006C)""",
    """CREATE TABLE cards (id int NOT NULL PRIMARY KEY, number varchar(20) COLLATE Latin1_General_BIN2 ENCRYPTED WITH
         (COLUMN_ENCRYPTION_KEY = dcs_column, ENCRYPTION_TYPE = DETERMINISTIC,
          ALGORITHM = 'AEAD_AES_256_CBC_HMAC_SHA_256') NULL)""",
    "INSERT INTO cards (id) VALUES (1)",
    "CREATE TABLE facts (id int NOT NULL, INDEX facts_all CLUSTERED COLUMNSTORE)",
    "INSERT INTO facts VALUES (1), (2)",
]
IN_THE_TRAPS = [
    "CREATE TABLE items (id int NOT NULL PRIMARY KEY)",
    "INSERT INTO items VALUES (1), (2)",
    "CREATE VIEW slow AS SELECT MAX(CHECKSUM(a.name, b.name, c.name)) AS n FROM sys.all_objects AS a "
    "CROSS JOIN sys.all_objects AS b CROSS JOIN sys.all_objects AS c",
    "CREATE TABLE lost (id int)",
    "CREATE VIEW broken AS SELECT id FROM dbo.lost",
    "DROP TABLE lost",
]


@dataclass(frozen=True)
class Server:
    host: str
    port: int
    password: str = field(repr=False)
    ca: Issued | None = None  # what signed the certificate it shows, for a server of the tests' own
    shown: Issued | None = None

    def connect(
        self, database: str = "master", user: str = "sa", password: str | None = None, autocommit: bool = True
    ) -> Any:
        """As an owner's own client is."""
        said = {
            "DRIVER": DRIVER,
            "SERVER": f"tcp:{self.host},{self.port}",
            "DATABASE": database,
            "UID": user,
            "PWD": self.password if password is None else password,
            "Encrypt": "yes",
            "TrustServerCertificate": "yes",
        }
        words = ";".join(f"{key}={braced(value)}" for key, value in said.items())
        return pyodbc.connect(words, timeout=10, autocommit=autocommit)

    def run(
        self,
        statements: Sequence[str],
        database: str = "master",
        user: str = "sa",
        password: str | None = None,
    ) -> None:
        """Each statement on its own, all of them tried: this server is far away, and says all that is wrong at once."""
        wrong = []
        with closing(self.connect(database, user, password)) as conn:
            for statement in statements:
                try:
                    with closing(conn.cursor()) as cursor:
                        cursor.execute(statement)
                        while cursor.nextset():
                            pass
                except pyodbc.Error as exc:
                    wrong.append(f"{statement[:90]!r}: {exc.args[-1]}")
        assert not wrong, "\n".join(wrong)

    def ask(self, statement: str, database: str = "master") -> Any:
        with closing(self.connect(database)) as conn:
            return conn.execute(statement).fetchval()

    @contextmanager
    def reach(self, cfg: ResolvedConfig) -> Iterator[Target]:
        yield Target(self.host, self.host, self.port, Tls("none"))  # as in a tunnel


@dataclass(frozen=True)
class Shop:
    server: Server
    reader: ResolvedConfig
    owner: ResolvedConfig  # who can write
    traps: ResolvedConfig


@contextmanager
def running() -> Iterator[Server]:
    """The server ``DCS_TEST_MSSQL`` names, or one in a container of its own, which shows a certificate its owner's own
    CA signed."""
    if already := os.environ.get("DCS_TEST_MSSQL"):
        host, port, password = already.split(":", 2)
        yield Server(host, int(port), password)
        return
    if platform.machine().lower() not in ("x86_64", "amd64"):
        pytest.skip(
            "Microsoft has no SQL Server for this processor: CI's x86 job runs it, or DCS_TEST_MSSQL names one"
        )
    from testcontainers.core.container import DockerContainer

    ca, password = authority(), f"Dcs1_{secrets.token_hex(12)}"
    shown = ca.server("db.shop.example", key=rsa_key())
    with tempfile.TemporaryDirectory() as made:
        folder = Path(made)
        folder.chmod(0o755)  # read by the server's own user in the container
        words = (
            ("server.pem", shown.pem),
            ("server.key", shown.key_pem),
            (
                "mssql.conf",
                "[network]\ntlscert = /dcs/server.pem\ntlskey = /dcs/server.key\ntlsprotocols = 1.2\n",
            ),
        )
        for name, text in words:
            (folder / name).write_text(text, encoding="ascii")
            (folder / name).chmod(0o644)
        container = (
            DockerContainer(IMAGE, docker_client_kw={"timeout": 600})
            .with_env("ACCEPT_EULA", "Y")
            .with_env("MSSQL_PID", "Developer")
            .with_env("MSSQL_SA_PASSWORD", password)
            .with_env("MSSQL_MEMORY_LIMIT_MB", "2048")
            .with_volume_mapping(str(folder), "/dcs", "ro")
            .with_volume_mapping(str(folder / "mssql.conf"), "/var/opt/mssql/mssql.conf", "ro")
            .with_exposed_ports(1433)
        )
        with container:
            host, port = container.get_container_host_ip(), int(container.get_exposed_port(1433))
            found = Server(host, port, password, ca, shown)
            try:
                ready(found)
            except pyodbc.Error:
                said = b"".join(container.get_logs()).decode(errors="replace")
                raise AssertionError(f"the server never answered:\n{said[-3000:]}") from None
            yield found


def ready(server: Server, seconds: int = 180) -> None:
    until = time.monotonic() + seconds
    while True:
        try:
            server.connect().close()
            return
        except pyodbc.Error:  # nothing listens yet, or its own databases are still being made
            if time.monotonic() > until:
                raise
            time.sleep(2)


def quoted(name: str) -> str:
    return "[" + name.replace("]", "]]") + "]"


def snippet(spec_text: str, user: str, password: str, database: str) -> str:
    """The spec's snippet as S-04 shows it, run as its owner would: all of it at once."""
    text = spec_text.replace("{{user}}", quoted(user)).replace("{{database}}", quoted(database))
    return text.replace("{{password}}", "N'" + password.replace("'", "''") + "'")


def config(server: Server, database: str, user: str, password: str) -> ResolvedConfig:
    settings = {"host": "db.example.com", "port": server.port, "database": database}
    return ResolvedConfig(settings, "basic", {"user": user, "password": password})


def open_shop(server: Server, spec_text: str) -> Shop:
    """The two databases, their owner, and the read-only user the spec's snippet makes for each."""
    words = {who: f"it's}};Dcs1_{secrets.token_hex(8)}" for who in ("dcs_owner", "dcs_reader", "dcs_trapped")}
    for database in (SHOP, TRAPS):
        server.run(
            [
                f"IF DB_ID(N'{database}') IS NOT NULL "
                f"ALTER DATABASE {database} SET SINGLE_USER WITH ROLLBACK IMMEDIATE",
                f"DROP DATABASE IF EXISTS {database}",
                f"CREATE DATABASE {database}",
            ]
        )
    server.run([f"IF SUSER_ID(N'{who}') IS NOT NULL DROP LOGIN {who}" for who in words])
    owner = words["dcs_owner"].replace("'", "''")
    server.run([f"CREATE LOGIN dcs_owner WITH PASSWORD = N'{owner}'"])
    server.run(
        [
            "CREATE USER dcs_owner FOR LOGIN dcs_owner",
            "ALTER ROLE db_owner ADD MEMBER dcs_owner",
            *IN_THE_SHOP,
        ],
        SHOP,
    )
    with closing(server.connect(SHOP)) as conn:
        for table, keys in (("codes", [*HYPHENS, "naïve"]), ("words", HOSTILE_KEYS)):
            conn.cursor().executemany(f"INSERT INTO {table} VALUES (?)", [(k,) for k in keys])
    server.run(IN_THE_TRAPS, TRAPS)
    server.run([snippet(spec_text, "dcs_reader", words["dcs_reader"], SHOP)])
    server.run([snippet(spec_text, "dcs_trapped", words["dcs_trapped"], TRAPS)])
    return Shop(
        server,
        reader=config(server, SHOP, "dcs_reader", words["dcs_reader"]),
        owner=config(server, SHOP, "dcs_owner", words["dcs_owner"]),
        traps=config(server, TRAPS, "dcs_trapped", words["dcs_trapped"]),
    )

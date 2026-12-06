"""Which database a SQL dump is for, from its first 64 KB (P1-T5a, ADR-0034)."""

from __future__ import annotations

import re

POSTGRES, POSTGRES_ARCHIVE, MYSQL, SQLITE, MSSQL = "postgres", "postgres-archive", "mysql", "sqlite", "mssql"
HEAD = 64 * 1024

_MYSQL = re.compile(
    r"^-- (mysql|mariadb) dump|/\*!\d{5}|/\*m!\d{6}|\bengine\s*=\s*\w+|\block tables `|\bauto_increment\b|^use `",
    re.M,
)
_POSTGRES = re.compile(
    r"^-- postgresql database (cluster )?dump|^set (search_path|standard_conforming_strings|client_min_messages)\b"
    r"|pg_catalog\.|^copy [\w.\"]+ (\([^)]*\) )?from stdin;|^\\(connect|restrict|unrestrict)\b|::regclass|\bserial\b",
    re.M,
)
_SQLITE = re.compile(r"^pragma foreign_keys\s*=|\bsqlite_sequence\b|^begin transaction;\s*$", re.M)
_MSSQL = re.compile(
    r"^go\s*$|\[dbo\]\.|^set (ansi_nulls|quoted_identifier|nocount) (on|off)|^use \[|\bnvarchar\(max\)|^print n?'",
    re.M,
)


def dialect(head: bytes) -> str:
    """``postgres-archive`` for ``pg_dump -Fc``; else the dialect whose marks the text shows most, PostgreSQL when
    there are none (standard SQL reads there)."""
    if head.startswith(b"PGDMP"):
        return POSTGRES_ARCHIVE
    text = head[:HEAD].decode("utf-8", "replace").lower()
    scores = {
        MSSQL: 3 * len(_MSSQL.findall(text)),
        MYSQL: 2 * len(_MYSQL.findall(text)) + min(text.count("`"), 50) // 10,
        SQLITE: 3 * len(_SQLITE.findall(text)),
        POSTGRES: 2 * len(_POSTGRES.findall(text)),
    }
    best = max(scores, key=lambda k: scores[k])
    return best if scores[best] > 0 else POSTGRES

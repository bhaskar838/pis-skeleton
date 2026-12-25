"""MariaDB (P5-T1c, ADR-0171): read as ``connectors/mysql`` reads MySQL, whose protocol and catalog it keeps. That class
asks the server which of the two it is where they part (the statement timer), and reads what only MariaDB has: tables
that keep their history (``WITH SYSTEM VERSIONING``: today's rows), sequences (left out), ``UUID`` and ``INET6``.

Its own certificate, which MariaDB 11.4 and later make at every start, cannot be pinned for longer than that: a server
needs one that stays, or a tunnel."""

from __future__ import annotations

from dcs_connector_mysql import MySQL


class MariaDB(MySQL):
    id = "mariadb"
    version = "1.0.0"


__all__ = ["MariaDB"]

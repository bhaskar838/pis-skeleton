"""The MariaDB connector without a server: its spec, and that it is MySQL's in everything else (its tests are in
``connectors/mysql``). ``test_mariadb_db.py`` runs it against a real one."""

from __future__ import annotations

from typing import Any

from dcs_connector_mariadb import MariaDB
from dcs_connector_mysql import MySQL
from dcs_connector_sdk.types import ResolvedConfig
from dcs_contracts.connector_spec import is_database


def unreachable(cfg: ResolvedConfig) -> Any:  # pragma: no cover - never entered here
    raise AssertionError("no test here reaches a server")


def test_the_spec_is_mysqls_under_its_own_name() -> None:
    spec, other = MariaDB(unreachable).spec(), MySQL(unreachable).spec()
    assert is_database(spec)
    assert (spec["connector"], spec["database"]["engine"]) == ("mariadb", "mariadb")
    assert spec["database"]["snippet"]["text"] == other["database"]["snippet"]["text"]
    assert spec["database"]["namespace"] == "database"


def test_a_user_may_have_a_longer_name_than_mysqls() -> None:
    def errors(connector: type[MySQL], user: str) -> list[str]:
        settings = {"host": "db.example.com", "port": 3306, "database": "shop"}
        cfg = ResolvedConfig(settings, "basic", {"user": user, "password": "a-password"})
        return connector(unreachable).settings_errors(cfg)

    assert errors(MariaDB, "u" * 80) == []
    assert errors(MariaDB, "u" * 81) and errors(MySQL, "u" * 33)

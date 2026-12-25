"""The database contract suite on SQLite (ADR-0153): a connector that keeps the contract has no findings, and each
way of breaking it is found. Engines run it against their own containers (``connectors/<engine>/tests``)."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Connection, create_engine, select, update
from sqlalchemy.exc import InterfaceError, SQLAlchemyError

from dcs_connector_sdk.rest import ConnectorError
from dcs_connector_sdk.sql import contract_test
from dcs_connector_sdk.sql.connector import DatabaseConnector, Target
from dcs_connector_sdk.sql.contract_test import Fixture
from dcs_connector_sdk.sql.testing import ORDERS, SPEC, SYNC, T0, Lite, build, nearby
from dcs_connector_sdk.types import CheckReason, CheckResult, ResolvedConfig, StreamDescriptor

KEY = "a-long-enough-key"


class Keyed(Lite):
    """Lite with a key it checks, and a port where nothing listens."""

    def dbapi_connect(self, cfg: ResolvedConfig, target: Target) -> Any:
        if target.port == 9:
            raise sqlite3.OperationalError("unable to open database file")
        if cfg.credentials.get("key") != KEY:
            raise sqlite3.InterfaceError("not this key")
        return super().dbapi_connect(cfg, target)

    def reason_for(self, exc: SQLAlchemyError) -> CheckReason:
        return "unauthorized" if isinstance(exc, InterfaceError) else super().reason_for(exc)


def toucher(path: Path) -> Any:
    def touch(n: int) -> None:
        engine = create_engine(f"sqlite:///{path}")
        with engine.begin() as conn:
            first = select(ORDERS.c.id).order_by(ORDERS.c.id).limit(n).scalar_subquery()
            conn.execute(
                update(ORDERS).where(ORDERS.c.id.in_(first)).values(updated_at=T0 + timedelta(days=30))
            )
        engine.dispose()

    return touch


def altering(path: Path) -> Any:
    def alter() -> None:
        with closing(sqlite3.connect(path, timeout=0.1)) as owner:
            owner.execute("ALTER TABLE orders ADD COLUMN extra INTEGER")
            owner.execute("ALTER TABLE orders DROP COLUMN extra")

    return alter


def fixture(path: Path, **changes: Any) -> Fixture:
    cfg = ResolvedConfig({"path": str(path)}, "api_key", {"key": KEY})
    base = Fixture(
        cfg=cfg,
        reach=nearby,
        stream="orders",
        cursor="updated_at",
        touch=toucher(path),
        owner=cfg,
        alter=altering(path),
    )
    return Fixture(**{**base.__dict__, **changes})


@pytest.fixture
def db(tmp_path: Path) -> Path:
    path = tmp_path / "shop.db"
    build(path)
    return path


def cases(findings: list[contract_test.Finding]) -> set[str]:
    return {f.case for f in findings}


def test_a_connector_that_keeps_the_contract_has_no_findings(db: Path) -> None:
    assert contract_test.run(Keyed, fixture(db), now=SYNC) == []


def test_the_suite_has_its_cases() -> None:
    assert contract_test.CASES == (
        "spec",
        "check",
        "discover",
        "values",
        "pages",
        "resume",
        "increment",
        "alter",
        "guards",
        "no_secret_logged",
    )


def test_a_spec_that_is_no_database_stops_the_suite(db: Path) -> None:
    class Api(Keyed):
        SPEC_DOC = {k: v for k, v in SPEC.items() if k != "database"} | {
            "streams": [
                {
                    "name": "rows",
                    "title": "Rows",
                    "primary_key": ["id"],
                    "cursor_field": None,
                    "default": True,
                }
            ]
        }

    class V1(Keyed):
        SPEC_DOC = SPEC | {"connector_spec_version": "1.0"}

    for cls in (Api, V1):
        findings = contract_test.run(cls, fixture(db), now=SYNC)
        assert cases(findings) == {"spec"}


def test_a_session_that_can_write_is_found(db: Path) -> None:
    class Writes(Keyed):
        def begin(self, conn: Connection) -> None:
            pass

    findings = [f for f in contract_test.run(Writes, fixture(db), now=SYNC) if f.case == "guards"]
    details = {f.detail for f in findings}
    assert "creating a table as the read-only user was not refused" in details
    assert "deleting as a user that can write was not refused" in details


def test_a_check_that_lets_anyone_in_is_found(db: Path) -> None:
    findings = contract_test.run(Lite, fixture(db), now=SYNC)  # no key checked, every port "reached"
    details = {f.detail for f in findings if f.case == "check"}
    assert details == {"a wrong key gave a passing check", "a closed port gave a passing check"}


def test_a_check_that_raises_or_fails_is_found(db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(self: Any, cfg: ResolvedConfig) -> CheckResult:
        raise RuntimeError("boom")

    monkeypatch.setattr(Keyed, "check", boom)
    details = {f.detail for f in contract_test.run(Keyed, fixture(db), now=SYNC) if f.case == "check"}
    assert details == {"the check raised RuntimeError"}  # nothing more is asked of a check that raises

    monkeypatch.setattr(Keyed, "check", lambda self, cfg: CheckResult(False, "vendor_error"))
    details = {f.detail for f in contract_test.run(Keyed, fixture(db), now=SYNC) if f.case == "check"}
    assert details == {
        "the check failed (vendor_error)",
        "a wrong key gave vendor_error",
        "a closed port gave vendor_error",
    }


def test_a_discovery_that_fails_or_wanders_is_found(db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fails(self: Any, cfg: ResolvedConfig) -> list[StreamDescriptor]:
        raise ConnectorError("unreachable")

    monkeypatch.setattr(Keyed, "discover", fails)
    assert {f.detail for f in contract_test.run(Keyed, fixture(db), now=SYNC) if f.case == "discover"} == {
        "discovery failed (unreachable)"
    }
    monkeypatch.undo()

    calls = iter(range(100))
    original = Keyed.discover

    def wanders(self: Any, cfg: ResolvedConfig) -> list[StreamDescriptor]:
        found = original(self, cfg)
        return (
            found
            if next(calls) % 2 == 0
            else [*found[1:], StreamDescriptor("Bad Name", "x", (), None, False)]
        )

    monkeypatch.setattr(Keyed, "discover", wanders)
    details = {
        (f.stream, f.detail) for f in contract_test.run(Keyed, fixture(db), now=SYNC) if f.case == "discover"
    }
    assert (None, "two discoveries differ") in details


def test_a_missing_table_or_cursor_is_found(db: Path) -> None:
    findings = contract_test.run(Keyed, fixture(db, stream="payments"), now=SYNC)
    assert [(f.case, f.detail) for f in findings] == [("discover", "the fixture's table was not found")]
    findings = contract_test.run(Keyed, fixture(db, cursor="amount"), now=SYNC)
    assert ("discover", "no key, or the cursor is not a candidate") in [(f.case, f.detail) for f in findings]


def test_an_increment_that_misses_a_change_is_found(db: Path) -> None:
    findings = contract_test.run(Keyed, fixture(db, touch=lambda n: None), now=SYNC)
    assert [(f.case, f.detail) for f in findings] == [
        ("increment", "an increment read other rows than those changed since the cursor")
    ]


def test_a_table_held_between_two_pages_is_found(db: Path, tmp_path: Path) -> None:
    class Holds(Keyed):
        """One transaction to the table's end, as PostgreSQL's would be: SQLite's own begins with a write only."""

        def begin(self, conn: Connection) -> None:
            super().begin(conn)
            conn.exec_driver_sql("BEGIN")

        def release(self, conn: Connection) -> None:
            pass

        def between_pages(self, conn: Connection) -> None:
            pass

    class LetsGo(Holds):
        def release(self, conn: Connection) -> None:
            DatabaseConnector.release(self, conn)

        def between_pages(self, conn: Connection) -> None:
            DatabaseConnector.between_pages(self, conn)

    findings = contract_test.run(Holds, fixture(db), now=SYNC)
    assert [(f.case, f.stream, f.detail) for f in findings] == [
        ("alter", "orders", "the owner cannot alter a table while DCS works on a page")
    ]
    build(tmp_path / "another.db")
    assert contract_test.run(LetsGo, fixture(tmp_path / "another.db"), now=SYNC) == []


def test_a_sql_engines_fixture_says_how_its_owner_alters_a_table(db: Path) -> None:
    findings = contract_test.run(Keyed, fixture(db, alter=None), now=SYNC)
    assert [(f.case, f.detail) for f in findings] == [
        ("alter", "for a SQL engine, the fixture says how the owner alters the table")
    ]


def test_a_table_that_loses_rows_when_it_is_altered_is_found(db: Path) -> None:
    def alter() -> None:
        with closing(sqlite3.connect(db)) as owner, owner:
            owner.execute("DELETE FROM orders WHERE id = 7")

    findings = contract_test.run(Keyed, fixture(db, alter=alter), now=SYNC)
    assert ("alter", "a table altered while it was read lost rows") in [(f.case, f.detail) for f in findings]


def test_pages_that_lose_rows_are_found(db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from dcs_connector_sdk.sql import connector as connector_module

    original = connector_module.SqlTable.records

    def drops_the_last(self: Any, rows: Any, counts: dict[str, int]) -> list[dict[str, Any]]:
        records = original(self, rows, counts)
        pages_of_two = self.connector.limits.page_rows == 2
        return records[:-1] if pages_of_two and len(records) == 1 else records

    monkeypatch.setattr(connector_module.SqlTable, "records", drops_the_last)
    found = {(f.case, f.detail) for f in contract_test.run(Keyed, fixture(db), now=SYNC)}
    assert ("pages", "pages of two rows did not read what one page does (or under 3 rows)") in found
    assert ("resume", "a snapshot over several syncs did not read every row once") in found


def test_a_value_of_another_kind_and_a_table_that_cannot_be_read_are_found(
    db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dcs_connector_sdk.sql import connector as connector_module
    from dcs_connector_sdk.sql.values import encode as original

    monkeypatch.setattr(
        connector_module, "encode", lambda value, cap=1 << 20: 1.5 if value == "n2" else original(value, cap)
    )
    found = {(f.case, f.stream, f.detail) for f in contract_test.run(Keyed, fixture(db), now=SYNC)}
    assert ("values", "orders", "a value is not text, a whole number, a boolean or null") in found


def test_a_table_that_cannot_be_read_is_found(db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from dcs_connector_sdk.sql import connector as connector_module

    original = connector_module.SqlTable.whole

    def refuses(self: Any, most: int) -> Iterator[Any]:
        if self.table.name == "audit_log":
            raise ConnectorError("forbidden")
        yield from original(self, most)

    monkeypatch.setattr(connector_module.SqlTable, "whole", refuses)
    found = {(f.case, f.stream, f.detail) for f in contract_test.run(Keyed, fixture(db), now=SYNC)}
    assert found == {("values", "audit_log", "the table could not be read (forbidden)")}


def test_a_secret_in_the_logs_is_found(db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import logging

    original = Keyed.check

    def chatty(self: Any, cfg: ResolvedConfig) -> CheckResult:
        logging.getLogger("dcs.test").info("connecting with %s", cfg.credentials.get("key"))
        return original(self, cfg)

    monkeypatch.setattr(Keyed, "check", chatty)
    found = [f for f in contract_test.run(Keyed, fixture(db), now=SYNC) if f.case == "no_secret_logged"]
    assert len(found) == 1


def test_without_an_owner_only_the_read_only_user_is_tried(db: Path) -> None:
    assert contract_test.run(Keyed, fixture(db, owner=None), now=SYNC) == []

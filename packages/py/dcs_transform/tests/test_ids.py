"""Deterministic core IDs (ADR-0045): the Python reference and the DuckDB SQL the loader stages with agree."""

from __future__ import annotations

import uuid
from collections.abc import Iterator

import duckdb
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from dcs_transform.ids import core_id, hash_sql, uuid_sql

SQL = f"SELECT {uuid_sql('h')} FROM (SELECT {hash_sql('$1', '$2', '$3', '$4', '$5')} AS h)"
text = st.text(st.characters(blacklist_categories=["Cs"], blacklist_characters="\x00"), max_size=40)


@pytest.fixture(scope="module")
def con() -> Iterator[duckdb.DuckDBPyConnection]:
    connection = duckdb.connect()
    yield connection
    connection.close()


def test_the_id_is_a_version_8_uuid_of_its_name() -> None:
    a = core_id("org_x", "person", "src", "t001_members", "M1")
    assert a.version == 8 and a.variant == uuid.RFC_4122
    # SHA-256 starts 6d900bbd7dd0c37a5b02...: hex digit 13 becomes the version (8), digit 17 the variant (5 -> 9).
    # Pinned: a change of the formula would give every stored core row a new ID (ADR-0045).
    assert a == uuid.UUID("6d900bbd-7dd0-837a-9b02-625943ca3f9e")
    others = {
        core_id("org_y", "person", "src", "t001_members", "M1"),
        core_id("org_x", "party", "src", "t001_members", "M1"),
        core_id("org_x", "person", "src2", "t001_members", "M1"),
        core_id("org_x", "person", "src", "t002_members", "M1"),
        core_id("org_x", "person", "src", "t001_members", "M2"),
        core_id("org_x", "person", "src", "t001_member", "sM1"),  # the separator keeps the parts apart
    }
    assert a not in others and len(others) == 6


@settings(max_examples=300, deadline=None)
@given(tenant=text, entity=text, source=text, stream=text, pk=text)
def test_duckdb_gives_the_same_id(
    con: duckdb.DuckDBPyConnection, tenant: str, entity: str, source: str, stream: str, pk: str
) -> None:
    row = con.execute(SQL, [tenant, entity, source, stream, pk]).fetchone()
    assert row is not None and row[0] == core_id(tenant, entity, source, stream, pk)


def test_no_key_no_id(con: duckdb.DuckDBPyConnection) -> None:
    assert con.execute(SQL, ["t", "e", "s", "st", None]).fetchone() == (None,)

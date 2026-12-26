"""The validate route's helpers, without a database (P2-T13b1, ADR-0071): the columns an unpivot leaves agree with the
compiler's, the type each kind of field needs, and which expressions are a ref."""

from __future__ import annotations

import pytest

from data_api.routers.dsl import UnpivotIn, _names, _ref, _target, row_columns
from dcs_common.problem import ProblemError
from dcs_dsl import DslError, DslType, Reference, unparse
from dcs_transform.compiler import _unpivot

COLUMNS = ["member_id", "jan_2025", "name", "feb_2025"]


@pytest.mark.parametrize(
    "unpivot",
    [
        None,
        {"columns": ["jan_2025", "feb_2025"], "name": "month", "value": "amount"},
        {"columns": ["feb_2025"], "name": "month", "value": "amount"},
        {"columns": ["member_id", "jan_2025", "name", "feb_2025"], "name": "column", "value": "cell"},
    ],
)
def test_row_columns_agree_with_the_compiler(unpivot: dict[str, object] | None) -> None:
    _, compiled, problems = _unpivot(unpivot, COLUMNS)
    assert problems == []
    model = UnpivotIn.model_validate(unpivot) if unpivot is not None else None
    assert row_columns(COLUMNS, model) == compiled


def test_reserved_columns_are_not_offered() -> None:
    snapshot = {"columns": [{"name": "a"}, {"name": "__dcs_row"}, {"name": "__DCS_x"}, {"nope": 1}, "b"]}
    assert _names(snapshot) == ["a"]
    assert _names('{"columns": [{"name": "b"}]}') == ["b"]
    assert _names(None) == []


def test_the_type_each_field_needs() -> None:
    assert _target(None, None) == (None, None)
    assert _target(None, "source_pk") == (DslType.TEXT, None)
    assert _target("person", "attributes.shoe_size") == (DslType.TEXT, None)
    assert _target("person", "full_name") == (DslType.TEXT, None)
    assert _target("person", "date_of_birth") == (DslType.DATE, None)
    assert _target("person", "marketing_opt_in") == (DslType.BOOL, None)
    # An enum is text here; its values are checked when the version is saved.
    assert _target("person", "gender") == (DslType.TEXT, None)
    assert _target("membership", "fee_minor") == (DslType.INT, None)
    assert _target("membership", "person_id") == (DslType.UUID, "person")
    for entity, field in ((None, "full_name"), ("starship", "name"), ("person", "warp_factor")):
        with pytest.raises(ProblemError) as raised:
            _target(entity, field)
        assert raised.value.status == 422


@pytest.mark.parametrize(
    ("expr", "entity"),
    [
        ("ref(person)", Reference("person")),
        (" ref( location ) ", Reference("location")),
        ('ref("person")', None),
        ("ref(person, party)", None),
        ('trim(col("a"))', None),
        ("ref(", None),
        ("", None),
    ],
)
def test_which_expressions_are_a_ref(expr: str, entity: Reference | None) -> None:
    assert _ref(expr) == entity


@pytest.mark.parametrize("expr", ["ref_of(order)", 'ref_of(order, "Orders!", col("no"))', "ref_of(1, 2, 3)"])
def test_a_reference_to_another_table_is_written_in_one_way(expr: str) -> None:
    found = _ref('ref_of(order, "orders", col("no"))')
    assert found is not None and found.key is not None
    assert (found.entity, found.stream, unparse(found.key)) == ("order", "orders", 'col("no")')
    with pytest.raises(DslError, match="ref_of"):
        _ref(expr)

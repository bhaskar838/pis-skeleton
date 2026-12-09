"""The confidence calibration (ADR-0061): bands of the raw confidence, a smoothed share per band that never falls as
the band rises, and the file shipped with the code. ``tests/mapping_benchmark`` fits that file on the corpus."""

from __future__ import annotations

import pytest

from mapping_worker.calibration import AGREES, DIFFERS, EDGES, RULES, SIMILARITY, Calibration, band, fit


def test_a_band_runs_from_its_edge_to_the_next() -> None:
    raws = (0.0, 0.49, 0.5, 0.59, 0.6, 0.7, 0.89, 0.9, 0.99, 1.0)
    assert [band(raw) for raw in raws] == [0, 0, 0, 0, 1, 2, 2, 3, 3, 4]
    assert band(0.6 - 1e-12) == 1  # a raw 0.6 that rounding left just below its edge stays in its band
    assert len(EDGES) == 5


def test_a_share_is_smoothed_and_never_falls() -> None:
    table = fit([(1.0, True)] * 14 + [(0.65, True)] + [(0.75, False)] * 3 + [(0.75, True)])
    assert table.counts == ((0, 0), (1, 0), (1, 3), (0, 0), (14, 0))
    # 0.6 (2/3) is above 0.7 (2/6): they pool, and then pool with the empty 0.5 band (1/2), to 3/7
    assert table.values == (0.43, 0.43, 0.43, 0.5, 0.94)  # fourteen right in fourteen is 15/16, not 1
    assert (table(0.65), table(0.95), table(1.0)) == (0.43, 0.5, 0.94)


def test_an_empty_table_says_even_odds() -> None:
    assert fit([]).values == (0.5,) * len(EDGES)


def test_the_shipped_file_has_every_table_and_its_bands() -> None:
    shipped = Calibration.load()
    assert set(shipped.tables) == {RULES, SIMILARITY, AGREES, DIFFERS}
    assert Calibration.from_json(shipped.to_json()) == shipped
    for table in shipped.tables.values():
        assert list(table.values) == sorted(table.values)
    with pytest.raises(ValueError, match="other bands"):
        Calibration.from_json({**shipped.to_json(), "edges": [0.5, 1.0]})


def test_the_model_tables_are_read_together() -> None:
    shipped = Calibration.load()
    for raw in (0.3, 0.8, 1.0):
        assert shipped.with_model(raw) == (shipped.table(AGREES)(raw), shipped.table(DIFFERS)(raw))

"""Calibrated confidence (P2-T4c, ADR-0061): what a classification's confidence has meant on the corpus.

The classifier's own confidence (``Classification.raw_confidence``) is a rule of thumb: lower when a rival scores
almost as high, when one column carries the target, or when the signals disagree. Calibrating it makes it a
measured share: of the corpus's table shapes whose raw confidence fell in the same band, how many had the right
target. τ_auto then means what it says: a 0.9 has been right nine times in ten.

* **Bands** of the raw confidence (``EDGES``): 0.5, 0.6, 0.7, 0.9 and 1.0, each up to the next.
* **Per shape**: a tenant's headers count once, so twelve monthly exports do not weigh twelve times.
* **Smoothed**: each band counts one right and one wrong shape more than it saw, so fourteen right in fourteen
  reads 0.94, not 1, and an empty band says 0.5.
* **Monotone**: a higher band never gets a lower value (adjacent bands that would are pooled).
* **One table per signal set**: the rules alone (``RULES``); the rules with the similarity, which the worker runs
  and uses when the model does not answer (``SIMILARITY``); and, from the model's recorded answers, the target when
  the model chose the same entity (``AGREES``) or another one (``DIFFERS``).

``calibration.json`` is fitted by ``tests/mapping_benchmark`` from ``fixtures/corpus/labels.json``, which also fails
when the shipped file no longer matches the classifier (``DCS_UPDATE_GOLDEN=1`` rewrites it).
"""

from __future__ import annotations

import json
from bisect import bisect_right
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from importlib import resources
from typing import Any

EDGES = (0.5, 0.6, 0.7, 0.9, 1.0)  # each band runs from its edge up to the next
FILE = "calibration.json"
RULES, SIMILARITY, AGREES, DIFFERS = "rules", "similarity", "model_agrees", "model_differs"


def band(raw: float) -> int:
    """The band of a raw confidence; below the first edge counts as the first band."""
    return max(0, bisect_right(EDGES, raw + 1e-9) - 1)


@dataclass(frozen=True)
class Table:
    values: tuple[float, ...]  # one per band: the share of shapes with the right target
    counts: tuple[tuple[int, int], ...]  # one per band: (right, wrong) shapes

    def __call__(self, raw: float) -> float:
        return self.values[band(raw)]


def _share(right: int, wrong: int) -> float:
    return (right + 1) / (right + wrong + 2)


def fit(outcomes: Iterable[tuple[float, bool]]) -> Table:
    """The table for (raw confidence, right) pairs, one per shape."""
    counts = [[0, 0] for _ in EDGES]
    for raw, right in outcomes:
        counts[band(raw)][0 if right else 1] += 1
    # pool adjacent violators: neighbouring blocks of bands merge until their shares rise
    blocks: list[list[Any]] = [[r, w, [i]] for i, (r, w) in enumerate(counts)]
    i = 0
    while i < len(blocks) - 1:
        a, b = blocks[i], blocks[i + 1]
        if _share(a[0], a[1]) > _share(b[0], b[1]):
            blocks[i] = [a[0] + b[0], a[1] + b[1], a[2] + b[2]]
            del blocks[i + 1]
            i = max(0, i - 1)
        else:
            i += 1
    values = [0.0] * len(EDGES)
    for right, wrong, bands in blocks:
        for j in bands:
            values[j] = round(_share(right, wrong), 2)
    return Table(tuple(values), tuple((r, w) for r, w in counts))


@dataclass(frozen=True)
class Calibration:
    tables: Mapping[str, Table]

    def table(self, name: str) -> Table:
        return self.tables[name]

    def with_model(self, raw: float) -> tuple[float, float]:
        """The target's confidence when the model chose the classifier's entity, and when it chose another one
        (``prompting.reconcile``'s ``agreed`` and ``differed``)."""
        return self.table(AGREES)(raw), self.table(DIFFERS)(raw)

    def to_json(self) -> dict[str, Any]:
        return {
            "edges": list(EDGES),
            "tables": {
                name: {"values": list(t.values), "counts": [list(c) for c in t.counts]}
                for name, t in sorted(self.tables.items())
            },
        }

    @classmethod
    def from_json(cls, doc: Mapping[str, Any]) -> Calibration:
        if tuple(doc["edges"]) != EDGES:
            raise ValueError("the calibration was fitted on other bands")
        return cls(
            {
                name: Table(tuple(t["values"]), tuple((int(r), int(w)) for r, w in t["counts"]))
                for name, t in doc["tables"].items()
            }
        )

    @classmethod
    def load(cls) -> Calibration:
        """The calibration shipped with this code."""
        text = (resources.files("mapping_worker") / FILE).read_text(encoding="utf-8")
        return cls.from_json(json.loads(text))

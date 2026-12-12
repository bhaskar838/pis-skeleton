"""Assessment (§7.3, plan D7, ADR-0091): which tools fit a business, which its data unlocks, and why, by rules alone.

Pure functions over manifests, the Business Profile and the DRP; the ``AssessmentWorkflow`` (P3-T5b) does the I/O.
"""

from control_api.assessment.conditions import Facts, Gap, Need, holds, needs
from control_api.assessment.explain import Explanation
from control_api.assessment.scoring import (
    AssignmentScorer,
    FactorResult,
    RuleScorer,
    Score,
    Status,
    Thresholds,
    ToolAssessment,
    UnlockHint,
    assess,
    core_for,
)

__all__ = [
    "AssignmentScorer",
    "Explanation",
    "FactorResult",
    "Facts",
    "Gap",
    "Need",
    "RuleScorer",
    "Score",
    "Status",
    "Thresholds",
    "ToolAssessment",
    "UnlockHint",
    "assess",
    "core_for",
    "holds",
    "needs",
]

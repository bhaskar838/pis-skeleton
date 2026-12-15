"""Relevance, eligibility and status for each tool (§7.3, plan D7, ADR-0091).

``assess`` is pure: the registry's tools (one manifest each), the Business Profile, the DRP, a scorer, the thresholds
and the plan's primary cap in; one ``ToolAssessment`` per tool out. The ``AssessmentWorkflow`` (P3-T5b) reads those
and keeps the result.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Final, Protocol

from control_api.assessment.conditions import Facts, Need, holds, needs, top_level
from control_api.assessment.explain import Explanation, explain
from dcs_contracts.tool_manifest import ToolManifest

RULE_SCORER: Final = "rule@1"


class Status(StrEnum):
    PRIMARY = "primary"
    SECONDARY = "secondary"
    LOCKED = "locked"
    NOT_RELEVANT = "not_relevant"


RANK: Final = {Status.PRIMARY: 0, Status.SECONDARY: 1, Status.LOCKED: 2, Status.NOT_RELEVANT: 3}


@dataclass(frozen=True)
class FactorResult:
    """One relevance factor of the manifest (``index`` into ``relevance.factors``) and whether it held."""

    index: int
    when: Mapping[str, Any]
    weight: float
    held: bool


@dataclass(frozen=True)
class Score:
    value: float  # 0..1
    factors: tuple[FactorResult, ...] = ()


class AssignmentScorer(Protocol):
    """Scores one tool's relevance for a business, 0..1, with the factors it used (§7.3). ``name`` is kept with every
    recommendation it made; an ``MLScorer`` from the engine team plugs in here."""

    @property
    def name(self) -> str: ...

    def score(self, tool: ToolManifest, profile: Mapping[str, Any], drp: Mapping[str, Any]) -> Score: ...


class RuleScorer:
    """v1: the manifest's base plus the weight of each factor whose condition holds, clamped to 0..1."""

    @property
    def name(self) -> str:
        return RULE_SCORER

    def score(self, tool: ToolManifest, profile: Mapping[str, Any], drp: Mapping[str, Any]) -> Score:
        facts = Facts(drp, profile)
        relevance = tool["relevance"]
        results = tuple(
            FactorResult(i, f["when"], float(f["weight"]), holds(f["when"], facts))
            for i, f in enumerate(relevance["factors"])
        )
        total = float(relevance["base"]) + sum(r.weight for r in results if r.held)
        # Rounded so that a sum such as 0.4 + 0.3 compares with τ as written.
        return Score(round(min(max(total, 0.0), 1.0), 6), results)


@dataclass(frozen=True)
class Thresholds:
    """τ_relevant and τ_primary (§7.3); the workflow reads them from the panel."""

    relevant: float = 0.35
    primary: float = 0.70

    def __post_init__(self) -> None:
        if not 0 <= self.relevant <= self.primary <= 1:
            raise ValueError("thresholds need 0 <= relevant <= primary <= 1")


@dataclass(frozen=True)
class UnlockHint:
    """One need of a Locked tool: met by closing any of ``gaps``; ``connectors`` are the manifest's catalog IDs that
    can supply one of them, in its order."""

    gaps: Need
    connectors: tuple[str, ...]


@dataclass(frozen=True)
class ToolAssessment:
    tool_id: str
    version: str
    category: str
    status: Status
    relevance: Score
    eligible: bool
    core: bool  # the manifest names the business's industry (or its group, or every business)
    overflow: bool  # a primary candidate beyond the plan's cap, so secondary
    unlock_hints: tuple[UnlockHint, ...]
    explanation: Explanation
    # whether each of ``top_level(requirements)`` holds, in the manifest's order
    requirements: tuple[bool, ...] = ()
    needs: tuple[Need, ...] = field(default=(), repr=False)


def core_for(tool: ToolManifest, industry: Any) -> bool:
    """Whether ``core_for_industries`` names the profile's industry code, its group (``retail.*``) or every business."""
    codes = tool["relevance"]["core_for_industries"]
    if "*" in codes:
        return True
    if not isinstance(industry, str):
        return False
    return industry in codes or ("." in industry and f"{industry.split('.', 1)[0]}.*" in codes)


def unlock_hints(tool: ToolManifest, lacking: Sequence[Need]) -> tuple[UnlockHint, ...]:
    catalog = tool.get("unlock_hints") or {}
    hints = []
    for need in lacking:
        connectors: dict[str, None] = {}
        for gap in need:
            if not gap.negated:  # connecting data never makes a test stop holding
                connectors.update(dict.fromkeys(catalog.get(gap.path, ())))
        hints.append(UnlockHint(need, tuple(connectors)))
    return tuple(hints)


def assess(
    tools: Sequence[ToolManifest],
    profile: Mapping[str, Any],
    drp: Mapping[str, Any],
    *,
    scorer: AssignmentScorer,
    thresholds: Thresholds,
    primary_cap: int,
) -> tuple[ToolAssessment, ...]:
    """Every tool's status (§7.3), primary candidates first by relevance up to ``primary_cap``; the rest of them are
    secondary. Ordered by status, then relevance (highest first), then tool ID."""
    if primary_cap < 0:
        raise ValueError("primary_cap must not be negative")
    ids = [t["id"] for t in tools]
    if len(set(ids)) != len(ids):
        raise ValueError("one manifest per tool")
    facts = Facts(drp, profile)
    industry = profile.get("industry")
    staged = []
    for tool in tools:
        score = scorer.score(tool, profile, drp)
        lacking = needs(tool["requirements"], facts)
        core = core_for(tool, industry)
        if score.value < thresholds.relevant:
            status = Status.NOT_RELEVANT
        elif lacking:
            status = Status.LOCKED
        elif tool["tier_hint"]["primary_eligible"] and score.value >= thresholds.primary and core:
            status = Status.PRIMARY  # a candidate until the cap is applied
        else:
            status = Status.SECONDARY
        staged.append((tool, score, lacking, core, status))

    candidates = sorted(
        (s for s in staged if s[4] is Status.PRIMARY), key=lambda s: (-s[1].value, s[0]["id"])
    )
    beyond = {s[0]["id"] for s in candidates[primary_cap:]}

    out = []
    for tool, score, lacking, core, status in staged:
        overflow = tool["id"] in beyond
        final = Status.SECONDARY if overflow else status
        hints = unlock_hints(tool, lacking) if final is Status.LOCKED else ()
        out.append(
            ToolAssessment(
                tool_id=tool["id"],
                version=tool["version"],
                category=tool["category"],
                status=final,
                relevance=score,
                eligible=not lacking,
                core=core,
                overflow=overflow,
                unlock_hints=hints,
                explanation=explain(final, score, lacking, facts, overflow=overflow, cap=primary_cap),
                requirements=tuple(holds(c, facts) for c in top_level(tool["requirements"])),
                needs=lacking,
            )
        )
    return tuple(sorted(out, key=lambda a: (RANK[a.status], -a.relevance.value, a.tool_id)))

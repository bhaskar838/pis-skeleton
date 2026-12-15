"""The marketplace's tools (§9.2 T-02, T-03; §10.1 ``GET /v1/registry/tools``; P3-T9b1, ADR-0096).

What organisations are offered: each active tool at the version the assessment reads (its newest published
release, else its newest imported one, never a pre-release: ``toolkit.assessable_tools``), as its manifest
describes it. Platform data, the same for every organisation. Whether a tool suits *this* business is the
recommendation's to say (``GET /v1/toolkit/recommendation``), and whether it is in the toolkit the activations'
(``GET /v1/toolkit/activations``). Staff see every version on ``/v1/admin/registry/tools`` (M-09).
"""

from __future__ import annotations

from typing import Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field

from control_api.assessment.conditions import top_level
from control_api.assessment.explain import requirement_words
from control_api.deps import OrgContext
from control_api.state import AppState
from control_api.toolkit import assessable_tools
from dcs_common.problem import not_found
from dcs_contracts.tool_manifest import ToolManifest

CATEGORY: Final = r"^[a-z][a-z_]{0,31}(\.[a-z][a-z_]{0,31}){0,2}$"  # the manifest's own pattern
QUERY_MAX: Final = 100
VIEWS: Final = "engine_api_v1."


class _Out(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AddonPrice(_Out):
    amount_minor: int = Field(description="In the currency's minor unit (paise, cents).")
    currency: str
    period: Literal["month"]


class OfferedTool(_Out):
    id: str
    name: str
    category: str
    kind: str
    description: str
    version: str = Field(
        description="The version assessed and activated: the newest published release, else the newest imported."
    )
    primary_eligible: bool = Field(description="It may be one of the plan's primary tools.")
    addon_price: AddonPrice | None = Field(
        description="Its price as an add-on; null when the manifest sets none."
    )
    outputs: list[str] = Field(description="The InsightResult block types it may show.")


class CategoryCount(_Out):
    category: str = Field(description="A top-level category: finance for finance.revenue.")
    count: int


class OfferedToolList(_Out):
    items: list[OfferedTool] = Field(description="By name, then ID.")
    categories: list[CategoryCount] = Field(
        description="Every offered tool's top-level category, whatever the filters, by name."
    )


class RequirementText(_Out):
    index: int = Field(description="Its place among the top-level requirements, as in a recommendation's.")
    text: str = Field(description="What it asks of the data, in words from the manifest alone.")


class OfferedToolDetail(OfferedTool):
    requirements: list[RequirementText] = Field(description="Empty: it needs no data in particular.")
    reads: list[str] = Field(description="The CBM entities it reads, through engine_api_v1.")
    schedule_default: str | None = Field(
        description="Cron for a newly activated tool; null: manual runs only."
    )


def _offered(m: ToolManifest, name: str) -> dict[str, Any]:
    price = m["tier_hint"]["addon_price"]
    return {
        "id": m["id"],
        "name": name,
        "category": m["category"],
        "kind": m["kind"],
        "description": m["description"],
        "version": m["version"],
        "primary_eligible": m["tier_hint"]["primary_eligible"],
        "addon_price": AddonPrice(**price) if price else None,
        "outputs": list(m["outputs"]),
    }


def top_category(category: str) -> str:
    return category.split(".", 1)[0]


def matches(tool: OfferedTool, q: str | None, category: str | None) -> bool:
    """``category`` is a category or one above it (``finance`` takes ``finance.revenue``); ``q`` is looked for, case
    ignored, in the name, the description, the category and the ID."""
    if category and not (tool.category == category or tool.category.startswith(category + ".")):
        return False
    words = (q or "").strip().casefold()
    if not words:
        return True
    return words in " ".join((tool.name, tool.description, tool.category, tool.id)).casefold()


async def _manifests(state: AppState, ctx: OrgContext) -> list[tuple[ToolManifest, str]]:
    async with state.db.org_tx(ctx.org_id, ctx.user.id) as s:
        return await assessable_tools(s)


async def offered(
    state: AppState, ctx: OrgContext, q: str | None = None, category: str | None = None
) -> OfferedToolList:
    tools = [OfferedTool(**_offered(m, name)) for m, name in await _manifests(state, ctx)]
    counts: dict[str, int] = {}
    for t in tools:
        counts[top_category(t.category)] = counts.get(top_category(t.category), 0) + 1
    return OfferedToolList(
        items=sorted((t for t in tools if matches(t, q, category)), key=lambda t: (t.name.casefold(), t.id)),
        categories=[CategoryCount(category=c, count=n) for c, n in sorted(counts.items())],
    )


async def detail(state: AppState, ctx: OrgContext, tool_id: str) -> OfferedToolDetail:
    for m, name in await _manifests(state, ctx):
        if m["id"] == tool_id:
            return OfferedToolDetail(
                **_offered(m, name),
                requirements=[
                    RequirementText(index=i, text=requirement_words(c))
                    for i, c in enumerate(top_level(m["requirements"]))
                ],
                reads=[v.removeprefix(VIEWS) for v in m["reads"]],
                schedule_default=m["schedule_default"],
            )
    raise not_found("There is no such tool in the marketplace.")

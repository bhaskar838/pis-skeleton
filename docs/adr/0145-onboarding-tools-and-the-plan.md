# ADR-0145: O-02 and O-03, the tools an organisation uses and its Acquisition Plan
- Status: Accepted (P4-T9b). Builds on ADR-0129 (the Acquisition Router), ADR-0128 (the catalog), ADR-0038
  (onboarding), ADR-0121 (S-03)
- Date: 2026-12-22
- Spec references: §5.2, §9 (O-02, O-03); Phase 4 plan D12, P4-T9b

## Context
ADR-0129 built the router and the plan's two routes, but no page sent a list or drew a plan, and nothing moved a
plan item from `planned`: its `status` and `source_id` columns were written by no one, so O-03's checklist could not
advance.

## Decision

### 1. O-02 `/onboarding/tools`, "What do you use?"
After the business profile and consent (consent's first acceptance now leads here, not to the upload centre). The
owner searches the catalog by words or by one of ten category chips (`CHIPS`; the search reaches every other) and
adds what is found, or types a name the catalog lacks ("Not listed"). The list holds at most 30 tools, each once
(a picked entry by its ID, a typed name by its folded name). The desktop or legacy toggle is asked only where the
owner's word decides (SPEC §5.2's router): a typed tool and a `hybrid` entry; for any other entry the catalog's
deployment decides, so asking would be a control that does nothing. "Make my plan" sends the list to
`POST /v1/acquisition-plan` and opens O-03; coming back starts from the plan as it stands. "Only spreadsheets or
exports?" links to the upload centre: the file-only path needs no plan.

Logos: the catalog holds none, and a vendor's logo is a trademark with its own terms of use, so each system is drawn
with a monogram until a source of logos is decided (P4-Q13).

### 2. O-03 `/onboarding/plan`, the plan
Each item as the API decided it: the channel (or, for one this release does not build, "coming later" and what is
offered meanwhile), the API's coverage, the objects it misses and the complement for them, the effort in words and
the other channels. "Did you mean ...?" is answered only by the owner's "Yes, it is", which sends the plan again
with that entry picked (D12: a suggestion is never taken by DCS). The action is the API's `offered` channel:
**Connect** opens S-03 for the connector with `?plan=<item>`, **Upload exports** the upload centre; done, the item
links to its source. Since P5-T9 (ADR-0167) a database opens S-04 and DCS Bridge S-07 the same way, the other channels
are links where they can be used, and a channel that cannot be used is "not available yet".

### 3. The checklist: `PATCH /v1/acquisition-plan/{item_id}`
`sources:write`, `{status: planned | connected | skipped, source_id?}`: a tool skipped, put back, or done. A source
is named only for a connected tool and must be the organisation's own (422 otherwise); another organisation's item is
404. The plan is returned. Audited as `acquisition_plan.item_updated` with the status and whether a source was named,
never a name. S-03 opened with `?plan=` ticks the item with the source it just connected, best effort (the source is
connected either way). A file item is ticked by the owner ("Mark done"), as an upload is not tied to a tool. A new
plan already keeps a connected item when its tool leaves the list (ADR-0129).

## Consequences
* O-03's progress is the owner's checklist, not a measure of data landed: O-05 (P4-T9d) follows the data.
* A skipped item is still re-planned by the next list that names its tool, keeping its status.

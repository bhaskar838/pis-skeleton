# ADR-0096: The marketplace's tools, and each requirement held or not
- Status: Accepted (P3-T9b1)
- Date: 2026-12-15
- Spec references: §7.2, §7.3, §9.2 T-02, T-03, §10.1; Phase 3 plan P3-T9b; ADR-0085, ADR-0091, ADR-0092

## Context
T-02 lists every tool with category filters, search, a price and an eligibility badge for the organisation. T-03
shows one tool: its description, its data requirements against the organisation's readiness (✓/✗), a sample of
its output, its version and price, and the activate button.

The registry's staff routes (ADR-0085) show every version with its image facts. An organisation needs only the
version it would get. The ✓/✗ marks need the DRP, which only the control worker reads (ADR-0092). The stored
recommendation keeps gaps only for Locked tools, so it cannot mark every tool's requirements today.

## Decision

### 1. What is offered
- `GET /v1/registry/tools` and `GET /v1/registry/tools/{tool_id}` (§10.1) serve each active tool at the version
  the assessment reads: its newest published release, else its newest imported one, never a pre-release
  (`toolkit.assessable_tools`). The marketplace and the recommendation therefore always describe the same version.
- A tool is its ID, name, category, kind, description, version, whether it may be primary, its add-on price
  (`tier_hint.addon_price`, null when the manifest sets none) and the block types it may show.
- The data is the platform's and the same for every organisation, so reading it is not audited. The routes still
  need `tools:read` in the caller's organisation, and the isolation suite attacks them as tenant routes.

### 2. Search and categories
- `q` (at most 100 characters) is looked for, case and surrounding spaces ignored, in the name, the description,
  the category and the ID.
- `category` is a category or one above it, in whole segments: `finance` takes `finance.revenue`, `fin` takes
  nothing. It must match the manifest's category pattern, or the request is refused with 422.
- Tools come by name, then ID. `categories` lists every offered tool's top-level category with its count, whatever
  the filters, so T-02 can draw its filters from it.
- The filtering runs in Python over the offered tools. The registry holds tens of tools. A search in the database
  can replace it if the registry grows large.

### 3. One tool
- `requirements` lists the manifest's top-level requirements (`conditions.top_level`: the root `all`'s conditions,
  or the root alone), each in words. `explain.requirement_words` builds the words from the manifest alone, with
  the assessment's own templates: alternatives are joined with "or", conditions that must all hold with "and", and
  `not` turns each test round. No tenant value is in them.
- `reads` names the CBM entities the tool reads, and `schedule_default` says whether it runs on its own.
- A tool that is not offered (unknown, retired, or with pre-releases only) is a 404 with the detail "There is no
  such tool in the marketplace."

### 4. Each requirement held or not
- The assessment records `requirements: [{index, held}]` in every item, whatever its status: whether each
  top-level requirement holds, as booleans only (`ToolAssessment.requirements`). `GET /v1/toolkit/recommendation`
  returns them. T-03 pairs them with §3's words by index.
- An item's content changes, so each organisation's next assessment, whatever asks for it, writes a new version
  once. Its `changes` list is empty, because no status moved.
- Versions assessed before this change have no requirements (`[]`). T-03 then shows the requirements without marks
  and offers to assess again. It marks them only when the item's version is the version offered.

### 5. Eligibility and price on T-02
- The page joins the latest recommendation (each tool's status) and the activations by tool ID. A tool missing from
  the latest recommendation is "Not assessed yet".
- The price is the manifest's add-on price. While `engine_bay.addons_free` holds, add-ons are free and the page
  says so. Plans and checkout come in P8.

### 6. A sample of the output
- ERI 1.0's manifest has no sample, only the block types a tool may show (P3-Q10). T-03 names those block types in
  words, and links to the organisation's latest run of the tool when it has one.

## Consequences
- T-02 and T-03 each make three small reads: the marketplace, the recommendation and the activations.
- When P3-T2b adds publishing and retiring, what is offered follows `assessable_tools`, so it changes with the
  assessment.
- A real output preview needs a contract change (ERI 1.1, an ADR and a version bump), recorded as P3-Q10.

# ADR-0099: T-04, my tools
- Status: Accepted (P3-T9c2). §2's interim schedule wording replaced by ADR-0103 §5 (P3-T7d3)
- Date: 2026-12-15
- Spec references: §9.2 T-04; Phase 3 plan P3-T9c, P3-T7d; ADR-0089, ADR-0090, ADR-0094, ADR-0098

## Context
The toolkit listing now carries each tool's run form and default schedule, and a tool can be paused or resumed
(ADR-0098). T-04 (`/toolkit/mine`) is where a person runs the toolkit's tools, follows their last runs and pauses
them. Scheduled runs come with P3-T7d.

## Decision

### 1. The page
- The page needs `tools:read`. It reads `GET /v1/toolkit/activations`. For people with `tools:run`, it also reads
  each tool's latest run from data-api (`GET /v1/tools/{tool_id}/runs?limit=1`, one small read per tool: a toolkit
  holds a handful).
- A line gives the number of tools, the primary places used and this month's sandbox minutes.
- Each tool is a card (an `article` named by the tool) with:
  - its name linking to T-03;
  - its tier and, when paused, "Paused";
  - the version that runs and the minor it is kept to;
  - its schedule in words;
  - its last run, linking to T-05, or "No runs yet".
- An empty toolkit links to T-01 and T-02.

### 2. Schedules
- `lib/mytools.ts` words the common cron shapes (every day, weekday, a day of the week or month, every hour). Any
  other cron is shown as it is.
- Until P3-T7d switches scheduled runs on, the card says that the tool runs on that schedule once scheduled runs are
  on, and that its runs start here until then.

### 3. Run now
- With `tools:run`, an active tool with a release in its minor offers "Run now". A tool with no parameters runs at
  once. Otherwise "Run now…" opens a form drawn from its `params_schema`:
  - one field per top-level property when every one is a plain string, number, integer, boolean, string choice
    (`enum`) or date (`format: date`), labelled by its title (else its name) with its description as help;
  - the parameters as JSON otherwise, starting from the schema's defaults.
- The form checks what it can (required, whole numbers, bounds, choices, length). Errors are tied to their field
  (`aria-invalid`, `aria-describedby`). The runs route checks the parameters against the schema again (ADR-0089),
  and its refusal is shown as it words it.
- Each form carries an idempotency key, sent as `Idempotency-Key`, so a double click starts one run. After a
  refusal the form takes a new key, because the refused request started nothing.
- A started run opens its T-05 page.
- A paused tool offers no run, and says to resume it first. The runs route would refuse it anyway (ADR-0094).

### 4. Pause and resume
- With `tools:manage`, each tool offers "Pause" or "Resume" (`PATCH /v1/toolkit/activations/{tool_id}`). The result
  is said in words, and every toolkit page is revalidated.

### 5. The tool's words
- A schema's titles, descriptions and choices are the tool's words. They are rendered as text only, never as HTML.

## Consequences
- Milestone B's pages are complete: T-01, T-02, T-03 and T-04. T-05 came in milestone A.
- P3-T7d replaces T-04's schedule wording with the activation's real schedule, edited, paused and resumed with it.
- An `ended` status ("remove from my tools") is still P3-Q9. Building it would add a button to T-04.

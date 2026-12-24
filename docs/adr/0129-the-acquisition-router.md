# ADR-0129: The Acquisition Router
- Status: Accepted (P4-T3a: the rules and the plan; P4-T3b: the model's suggestion, §5). Implements SPEC §5.2 and
  plan D12. Builds on ADR-0128 (the catalog) and ADR-0048 (the Model Gateway)
- Changed by ADR-0167 (P5-T9): databases and the Bridge, asked per tool; §1's rule 2 and `built` are as that ADR says
- Date: 2026-12-20
- Spec references: §5.1 (channels, P11's order), §5.2, §11.1 (`acquisition_plan_item`, `catalog_candidate`);
  Phase 4 plan D12 and P4-T3

## Context
In onboarding the owner lists the tools the business uses (O-02): picked in the catalog's search, or typed when not
listed. For each one §5.2's router says how DCS gets the data: which channel, what the API reaches and misses, how
much work it is. O-03 shows the result as a checklist the owner works through. Plan D12 keeps the router to rules,
with one model call for a typed name nothing in the catalog matches, and forbids the model (or anything else)
picking an entry silently.

## Decision

### 1. The rules (`acquisition.route`, pure)
For a catalog entry, in §5.2's order:
1. a connector this deployment ships (an active `connector_version`) with `FULL` or `PARTIAL` coverage: **API**.
   Effort LOW for a sign-in (`oauth2`), MED for keys. A `PARTIAL` API whose gaps are named gets a complement for
   them: its browser recipe if it has one, else files (with the export guide);
2. a desktop or self-hosted system: **BRIDGE** when the catalog names an adapter, **DATABASE** when a self-hosted
   one names an engine, else files with DCS's people (CONCIERGE) as the option;
3. a published browser recipe: **BROWSER** (recipe mode);
4. otherwise **FILE**, with the AI navigator (BROWSER) as the option.

A tool the catalog does not know gets **FILE**, with the AI navigator (for a web app) and CONCIERGE as options. File
work is MED with an export guide and HIGH without; BRIDGE and DATABASE are HIGH. Where a tool runs is the entry's
`deployment`; the owner's word (O-02's desktop or legacy toggle) decides only for a `hybrid` entry or a tool the
catalog does not know.

The rules name channels this release does not build yet (DATABASE and BRIDGE in P5, BROWSER in P6): the item says so
(`built` false) and offers files meanwhile (`offered: FILE`), as the plan's scope asks. §5.2's other inputs, the
tenant's region and plan tier, change nothing yet: no entry differs by region, and plans are P8's.

### 2. Matching what the owner typed
A picked entry must be one the catalog offers (in the release, enabled), else 422 with the tool's pointer. A typed
name is normalised as the catalog's search does it (ADR-0128) and compared with every offered entry's names:
- exactly one of its names: that entry (`match: name`);
- otherwise the closest by trigram `similarity` at or above the panel's `wheels.catalog_match_percent` (60) is a
  **suggestion** (`by: trigram`): "Did you mean ...?". The item stays a tool the catalog does not know, planned as
  such, until the owner picks the entry, which is listing it again with its `catalog_id`;
- below the score, the model is asked with the 20 closest entries (§5); its answer is a suggestion too
  (`by: model`).

`similarity` (whole names), not `word_similarity`: "Zoho" must not land on one of several Zoho products. A typed name
the catalog does not know is kept as a `catalog_candidate` once per organisation and name (`name_key`), with the
suggestion as its `normalized_guess`, for M-04's triage; a guess changes only while the candidate is `new`.

### 3. The plan (Control migration 0024)
`acquisition_plan_item` holds one row per tool and organisation, keyed by the entry's ID or `free:` and the name's
key. `POST /v1/acquisition-plan` (`sources:write`, at most 30 tools) replaces the plan with the list in one
transaction: a tool listed again keeps its row (and its ID), a tool no longer listed is removed unless it is
`connected`, and the plan is returned. `GET /v1/acquisition-plan` (`sources:read`) reads it. `status` (`planned`,
`connected`, `skipped`) and `source_id` belong to O-03's Connect (P4-T9b). RLS scopes rows to the organisation.

The request is audited as `acquisition_plan.updated` with counts only (tools, known, suggested, API). Names are
never logged or audited: an owner may type anything.

### 4. Time
Matching is one query per typed name, a scan of a few hundred entries, in one transaction, and the write is
another. A list of 30 plans well inside §5.2's 5 seconds; the model's calls have 3 seconds of it, all at once.

### 5. The model's suggestion (P4-T3b)
Only the mapping worker holds the Model Gateway (import-linter D3), so control-api runs `NormaliseToolWorkflow` on
queue `mapping` for each name nothing matched closely, all at once, and waits at most three seconds (the workflow's
execution timeout, one attempt, and the same bound on control-api's own wait, so Temporal out of reach cannot hold
the plan either). It asks only when the panel's `fuel_lines.tool_normalisation` is on and the organisation's LLM
processing is not off (the platform switch and its consent, ADR-0038); the worker checks the same again.

`normalise_tool@v1` shows the model the name as typed and the closest entries as `<id>: <name>` lines: catalog data,
never a tenant's records, so there is nothing to mask, and the gateway still scans the rendered prompt for personal
data (a name that looks like an e-mail address is never sent). The answer's schema allows an ID or `none`; the
worker keeps an ID only if it is one of the entries shown, and control-api checks that again. Calls are metered,
budgeted and cached per organisation like any other (ADR-0056): the same name asked twice costs once. Any trouble (the
model unavailable, an unusable answer, a spent budget, no in-region route) leaves the trigram's word and the plan goes
on; nothing is retried, since a retry could not finish within the plan's time.

The mapping worker shares its eight activity slots with mappings, so a suggestion can miss its three seconds while
the worker is busy; the owner then sees the trigram's word alone and can still pick from the search. In dev and CI
the fake provider stands in with a rule, never a judgement: the entry whose name is the typed one with case and
spaces folded, else `none` (`normalise.dev_answer`).

## Consequences
- O-02 and O-03 (P4-T9b) draw from these two routes; S-02's "Request a connector" can reuse the candidates.
- A new channel (P6) changes `Known.reads` and nothing else: the rules already name it (ADR-0167; first a list, `BUILT`).
- The catalog's research (P4-T1) improves the plan without code: gaps, guides, recipes, adapters and engines are
  read from the seeds.

## Alternatives considered
- **The model picks the entry (or control-api calls a model).** Rejected by D12 and D3: a model's word is a
  proposal for a person, and only the mapping worker may reach a model.
- **Take a close trigram match as the entry.** Rejected by D12: "Zoho Bks" is Zoho Books to a person, but a wrong
  guess would connect the wrong system; the owner confirms.
- **Plan items appended per request (a plan history).** O-03 is a checklist of what the business uses now;
  replacing it by the list, keyed per tool, keeps progress without a history nobody reads.

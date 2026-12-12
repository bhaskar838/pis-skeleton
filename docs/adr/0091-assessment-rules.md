# ADR-0091: Assessment: the requirements evaluator, the RuleScorer and statuses
- Status: Accepted (P3-T5a)
- Date: 2026-12-13
- Spec references: §7.3, §7.4; Phase 3 plan D7, P3-T5a; ADR-0082

## Context
§7.3 decides, for each published tool, whether a business gets it as a Primary tool, can add it as a Secondary one,
needs more data first (Locked), or should not be offered it (Not relevant). It reads the tool's manifest (ADR-0082:
requirements over DRP paths, relevance factors that may also read the Business Profile, `tier_hint`,
`core_for_industries`, `unlock_hints`), the Business Profile, the DRP and the plan's primary cap. Plan D7 rules out a
model: the decision and its explanation must be deterministic and explainable. P3-T5b's `AssessmentWorkflow` keeps
recommendation versions; this ADR is the pure part it calls.

## Decision

### 1. A pure package: `control_api.assessment`
`assess(tools, profile, drp, *, scorer, thresholds, primary_cap)` takes one manifest per tool and returns one
`ToolAssessment` per tool: status, relevance with its factors, eligibility with what is lacking, `core`, `overflow`,
unlock hints and an explanation. It reads and writes nothing. import-linter's contract "Assessment decides by rules
alone (D7)" keeps model clients, boto3, HTTP, database, Redis and Temporal out of it.

### 2. Conditions
- A path reads the DRP, or the Business Profile when it starts with `profile.`. It walks objects only (no list
  indexes).
- **A path that does not resolve, or resolves to null, is missing**: the DRP writes null for "not known" (`dq_score`
  until P7, `history` without dates, `b2c_ratio` without typed parties). A missing path fails every test but
  `exists: false`, as ADR-0082 says, so `eq: null` never holds.
- Equality is JSON's: `true` is not `1`, `1` is `1.0`. `gt`…`lte` hold only between numbers. `in` checks membership in
  the manifest's list. `contains_any` and `contains_all` need a list on both sides. An operator the registry would
  refuse fails.

### 3. What a failing requirement lacks: needs, then unlock hints
`needs(condition)` returns what a failing condition lacks as **needs that must all be met, each met by closing any one
of its gaps** (a conjunction of disjunctions). A gap is a test that must start holding or, under `not`, stop holding,
with the value the path holds now.

| Condition | What it needs |
|---|---|
| `all` | the needs of each failing child |
| `any` | the children's needs, distributed |
| `not` | what breaks the inner condition |

What breaks a condition is the mirror image: an `all` breaks when any child breaks, an `any` when every holding child
breaks, and a `not` when its inner condition is met.

Repeated gaps and needs go, and so does a need that another need's gaps imply. Beyond 20 needs, an `any` folds its
alternatives into one need: weaker, never wrong.

For a Locked tool, each need becomes an `UnlockHint`: its gaps and the connector catalog IDs the manifest's
`unlock_hints` names for them, in the manifest's order. A gap that must stop holding names no connector, because
connecting data never makes a test stop holding.

`ref.revenue_by_month` without invoices or payments has one need: at least a month of invoices, or at least a month of
payments. Its connectors are Zoho Books, Tally Prime, QuickBooks Online and Razorpay.

### 4. The `AssignmentScorer` Protocol and the `RuleScorer`
- `AssignmentScorer` has a `name` and `score(tool, profile, drp) -> Score` (a 0..1 value and the factors it used).
  The name will be kept with each recommendation (P3-T5b), and an `MLScorer` plugs in through the same interface.
- v1's `RuleScorer` (`rule@1`) is the manifest's `base` plus the weight of each factor whose condition holds. The sum
  is clamped to 0..1 and rounded to six places, so 0.4 + 0.3 meets a τ of 0.70 as written.

### 5. Statuses (§7.3), the plan's top K, and order
- Relevance comes first: a tool below **τ_relevant (0.35)** is **not relevant**, eligible or not, and gets no hints.
- Otherwise a tool that lacks anything is **locked**.
- Otherwise it is a **primary** candidate when `tier_hint.primary_eligible` holds, relevance is at least
  **τ_primary (0.70)** and the tool is **core** for the business. Anything else is **secondary**.
- **Core** replaces §7.3's `tool.category in core_categories(profile)` with ADR-0082's `core_for_industries`: the
  profile's industry code, its group (`retail.*`), or `*` for every business. A business whose industry is `other`,
  or not given, is core only for `*` tools, because the manifest pattern cannot name `other`.
- The plan's cap K keeps the top K candidates by relevance, ties by tool ID. The rest become secondary with
  `overflow`.
- Results are ordered by status, then relevance (highest first), then tool ID. The thresholds are arguments that must
  satisfy 0 ≤ τ_relevant ≤ τ_primary ≤ 1; P3-T5b reads them from the panel (Engine bay), and P3-T6 sets the cap.

### 6. Explanations, templated
The text comes from templates; no model writes or rephrases it in this phase. It names only three kinds of
information: what the manifest asked for, the Business Profile's option titles and the DRP's counts. Of a list the
tenant's data fills (sales channels, for example), only the manifest's values that matched are named, never the
tenant's own strings.

- **Recommended** (primary or secondary): "Recommended because …", made of the clauses of up to three factors that
  raised the score, heaviest first. For example: "you have 26 months of invoice data", "you earn through
  subscriptions", or "you chose the goal “Grow sales”". With none: "Recommended: your data has what it needs."
- **Overflow:** a secondary tool that overflowed adds "It is an add-on because your plan includes K primary tools, and
  those fit you better."
- **Locked:** "Locked: it needs …", with up to three needs, their alternatives joined by "or". For example: "at least
  1 month of invoice data or at least 1 month of payment data". A gap that must stop holding is said the other way
  round ("fewer than 12 months …").
- **Not relevant:** the clauses of factors that lowered the score, else "Not suggested: it is meant for businesses
  unlike yours."
- **Unknown paths** fall back to plain words ("more invoice data", "more data"), never to a raw path.
- **Formatting:** text is English; numbers are grouped in thousands (1,240) in every region; entity names are the
  CBM's labels.
- **Structured parts:** each explanation keeps its clauses (`reasons`) beside its text. The assessment also keeps the
  factors and gaps the clauses came from, with the values they read, so T-01 can lay them out or word them per locale.

## Alternatives considered
- **A model ranks or explains tools.** D7 rules it out: the result must be reproducible from the manifest and the DRP,
  and explainable to an owner.
- **Null as a value, compared like any other.** Then `exists: true` would hold for a quality score nobody has
  computed yet. In the DRP, null means not known, so it reads as missing.
- **A flat list of failing tests as the unlock hint.** That cannot say whether a tool needs invoices *and* payments
  or invoices *or* payments; needs keep that difference, and T-01 links each need to the connectors that meet it.
- **Indian digit grouping (12,40,000).** The web app's source pages use it (`toLocaleString("en-IN")`), but the
  platform serves four regions (ADR-0012), and an assessment does not know who will read it. The factors and gaps are
  kept, so T-01 can word numbers per locale.

## Consequences
- T5b only has to read the active tools, the latest DRP, the profile and the panel's thresholds, call `assess`, and
  keep the result with the DRP and profile versions it used.
- A manifest's `unlock_hints` should name a connector for each requirement path. A path without one gets a hint with
  no connector, and T-01 shows the missing data alone.
- Changing a template changes the next assessment's words, not its statuses. Recommendation versions keep the text
  they were made with.

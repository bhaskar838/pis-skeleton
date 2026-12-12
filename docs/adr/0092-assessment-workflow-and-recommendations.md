# ADR-0092: The assessment workflow and toolkit recommendation versions
- Status: Accepted (P3-T5b1)
- Date: 2026-12-13
- Spec references: §7.3, §11.1 (T-01); Phase 3 plan P3-T5b; ADR-0070, ADR-0085, ADR-0089, ADR-0091

## Context
ADR-0091 decides, for one business and a list of manifests, each tool's status. Something has to run it when what it
reads changes, keep what it said, and show the change: a load that writes a new DRP, a Business Profile edit, a tool
imported, published or retired, a plan or panel change, or a person who asks. The DRP lives in the tenant database,
and of the workers only the control worker holds tenant credentials (`TenantRw`). `drp.updated` is a best-effort
Redis event (ADR-0070): a trigger that relies on it can be lost.

P3-T5b is split in two. **T5b1** (this ADR): the workflow, the recommendation store and its diff, the two routes and
the panel settings. **T5b2**: the triggers that ask for an assessment when its inputs change.

## Decision

### 1. One `AssessmentWorkflow` per tenant, asked by signal-with-start
- ID `wf:assessment:<tenant>:toolkit`, on queue `control`; its one activity, `assessment.assess`, runs on the
  control worker.
- Every request, whatever its source, is `reassess(reason)` sent with signal-with-start
  (`WorkflowStarter.signal_with_start`, `toolkit.request`). If no assessment is running, the request starts one.
  If one is running, it sees the request and assesses once more when the current round ends. Requests that arrive
  during one round are merged into a single next round, and none is lost.
- After 50 rounds in one run, a run that has been asked again continues as new. The reasons it has not assessed go
  with it, in `AssessmentInput.reasons`.
- The activity has 2 minutes and up to 8 attempts. `AssessmentRefused` is not retried: the organisation does not
  carry that tenant, or the tenant's credentials cannot be read.
- Reasons come from a fixed list: `drp`, `profile`, `tools`, `plan` and `person`. Anything else is dropped before it
  is kept.

### 2. What an assessment reads
- **Tools.** Each active tool's newest published version, else its newest imported one, chosen as runs choose
  (ADR-0089). Pre-releases are never read, and neither are retired tools. Tools belong to the registry, not to an
  organisation, so every organisation is assessed against the same list.
- **The business.** The organisation's Business Profile and its `profile_version`.
- **The panel.** Three Engine bay settings: `relevant_percent` (35), `primary_percent` (70) and `primary_tool_cap`
  (5). A primary threshold set below the relevance threshold counts as equal to it. Until P3-T6 gives plans their
  own cap, the panel's cap is every plan's.
- **The DRP.** The tenant's latest snapshot (`drp.snapshot`, newest `generated_at`), read through `TenantRw`. Before
  the first load there is none, and every requirement then lacks its data.

### 3. Versions: `toolkit_recommendation` (Control migration 0015)
- One row per version and organisation (`UNIQUE (org_id, version)`).
- Each row keeps:
  - the items;
  - the settings;
  - the scorer's name;
  - the tool versions assessed;
  - the DRP's `content_hash` and `generated_at`;
  - the profile version;
  - the reasons.
- `content_hash` is SHA-256 over the items, the settings and the scorer. An assessment that would say what the
  latest version says adds nothing.
- Writers are serialised per organisation by a transaction advisory lock (`toolkit:<org>`).
- RLS scopes the rows to the organisation. The app role may only `SELECT` and `INSERT`, so a version never changes.
- An item holds:
  - the tool's ID, version, name and category;
  - its status and relevance;
  - the factors with their weights and whether each held;
  - eligibility, `core` and `overflow`;
  - unlock hints;
  - the templated explanation (ADR-0091).
- **The Control DB holds no strings from the tenant's rows.** A gap keeps the value its path holds now only when
  that value is a number or a boolean (a count, a month span, a flag). Anything else becomes null. The
  explanation's words come from templates, the manifest and the profile's titles (ADR-0091 §6).
- A new version publishes `toolkit.recommendation_updated` with its number on the organisation's channel. The event
  is only a hint for open pages: the version is in the table whether or not anyone hears it.

### 4. The diff
`changes(before, after)` compares two versions by tool ID and lists each tool whose status changed:

| Kind | Meaning |
|---|---|
| `added` | The tool was not in the previous version. |
| `removed` | The tool is not in this version. |
| `unlocked` | Locked or not relevant before; primary or secondary now. |
| `locked` | Locked now. |
| `changed` | Any other status change. |

Each change carries the tool's name and both statuses. The diff is computed on read and is not stored, so it always
compares two kept versions.

### 5. Routes
| Route | Permission | Answers |
|---|---|---|
| `POST /v1/assessments` | `tools:read` | 202 `{"status": "requested"}` with reason `person`. 409 `org-not-active` before provisioning finishes. |
| `GET /v1/toolkit/recommendation` | `tools:read` | The latest version: its inputs, its items in the assessment's order, `previous_version` and `changes`. 404 `no-recommendation` before the first version. |

- Both routes act only on the caller's organisation and tenant. The isolation suite attacks both, and checks that A
  never reads B's recommendation (B's DRP differs from A's).
- Asking for an assessment is not audited. It changes nothing a person decided, and each version records its reasons.

### 6. What T5b2 adds
Assessments asked for by what changes their inputs:
- **A load or replay** whose DRP snapshot is new: the transform workflow runs an activity on queue `control` that
  sends the request. This is durable, unlike `drp.updated`.
- **A Business Profile edit**, with reason `profile`.
- **A tool imported, published or retired**: every active organisation, with reason `tools`.
- **A change to the three panel settings, and later a plan change**: every affected organisation, with reason
  `plan`.

## Consequences
- What the assessment reads changes seldom, and identical results add no row. The table grows with real changes,
  not with requests.
- The diff can say "unlocked by your last load". T-01 (P3-T9a) can show it without recomputing anything.
- Every organisation is assessed against every active tool. A tool limited to some organisations, or to some
  regions, needs a filter here first; none exists in Phase 3.
- The workflow holds no state between runs. The table is the state, so a lost workflow loses nothing: the next
  request starts a new one.

# ADR-0106: Deciding action proposals: approve, reject, comment, never execute
- Status: Accepted (P3-T8c1). Builds on ADR-0088 (results in the tenant DB), ADR-0105 (the proposal card) and plan
  D9 (decisions go through control-api and a workflow). T-06's open proposals and pins: ADR-0107 (P3-T8c2)
- Date: 2026-12-16
- Spec references: §7.6 ("Action proposals carry a governance_level of 0–4 ... The exoskeleton supports approve /
  reject / comment and stores the decision. It does not execute anything"), §9.2 T-05 and T-06; Phase 3 plan
  P3-T8c

## Context
A tool may propose actions, each with a governance level from 0 (informational) to 4 (high impact, needs more than
one approver). The tool runner keeps them in `results.action_proposal`. Tenant schema 0014 already has the
append-only `results.action_decision`. T-05 shows the proposals (ADR-0105) but nobody could decide them. The RBAC
policy has `actions:approve_basic` (levels 0-1: owner, admin, analyst) and `actions:approve_elevated` (2 and above:
owner and admin).

control-api never opens a tenant database (plan D9). The worker that writes `results` is the tool runner. Its queue
`tools` runs at most four activities at a time, and each one is a sandbox attempt that may take minutes.

## Decision

### 1. One route, one workflow, a queue of its own
`POST /v1/proposals/{proposal_id}/decisions` takes `{decision: approve | reject | comment, comment?}`. The caller
needs `insights:read` and at least one of the two approval permissions.

control-api runs `ProposalDecisionWorkflow` and waits up to 30 seconds, as for mapping decisions (ADR-0063). The
workflow runs on queue `results`. The tool runner serves that queue with a second Temporal worker in the same process,
so a decision never waits behind sandbox attempts. The worker's activity `results.decide_proposal` connects as
`<tenant>_rw`.

The workflow input carries the caller's organisation, tenant and user, both permission flags as booleans, and the
comment. The organisation and tenant come from the membership, never from the request.

### 2. The rules, applied where the decision is stored
The activity takes the proposal's row `FOR UPDATE` in one transaction, then:
- **Not in this tenant:** `not_found`, so 404. Another organisation's proposal is answered the same way.
- **Who may approve or reject:** level 0-1 needs `basic`, level 2 and above needs `elevated` (`forbidden`, 403). A
  comment needs either one, and may be added whatever the status.
- **Only an open proposal is decided:** otherwise `closed` (409).
- **Expiry:** if `expires_at` has passed, the proposal is marked `expired` then and there (`expired`, 409).
- **Reject:** one rejection closes a proposal at any level.
- **Approve:** below level 4, one approval closes it as `approved`. Level 4 is `approved` once two different people
  approved it. The same person approving twice is refused (`approved_already`, 409).
- **Stored:** each decision is a row in `results.action_decision`, with its comment and `decided_by` (the user ID).
  Only a status change updates the proposal (`status`, `decided_at`).

The row's ID comes from control-api. A retried activity finds its own row and gives the same answer. With an
`Idempotency-Key`, control-api derives the ID from the key, the person and the proposal (UUIDv5), so a repeated
request also decides once.

Nothing is executed. The proposal's status is all that changes. Handing proposals to agents is future work (§7.6).

### 3. Audited without the words
After a stored decision, control-api appends `action_proposal.approved`, `.rejected` or `.commented` to the
organisation's audit chain. The details hold the level, the new status, the approvals, the run and the tool.

A comment is a person's words, so it never enters:
- the audit details;
- a log line;
- the workflow's result;
- the live event `action_proposal.updated`, which carries the proposal and run IDs, the status and the approvals
  count, on the org's channel.

The comment is stored in the tenant DB. data-api serves it to the organisation's members with `insights:read`.

### 4. Reading and showing decisions
- **data-api:** `GET /v1/results/runs/{tool_run_id}` gives each proposal its `decisions`, oldest first, plus
  `approvals` (different people) and `approvals_needed`.
- **ProposalCard** (now its own module, so T-05's list can use it without the chart renderer) shows:
  - "1 of 2 approvals" while a level-4 proposal waits;
  - the history, each line as "Approved by …" with its time and the comment as text;
  - Approve, Reject and Add comment, for the person the level allows.
- **Names:** "You" for the person's own decisions. Owners and admins can read the team (`members:read`), so they see
  names; everyone else sees "A colleague".
- **After approving a level 4:** a person who approved it is not offered Approve again; they are told a second person
  must.
- **T-05** shows each proposal once: inside the insight whose block names it, else in "Proposed actions".
- **Answers:** the server action shows the API's answer in its own words and refreshes the page.

## Consequences
- Proposals can be decided on T-05 now. T-06 (P3-T8c2) reuses the card and the server action.
- A level-4 proposal needs two people with `actions:approve_elevated`. An organisation with a single owner and no
  admin cannot approve one, and that is the point of level 4.
- No one is notified that a proposal waits for them. The in-app feed of open proposals is T-06's. A notification per
  proposal would need a rule for which people to tell, which belongs with the approval inbox (P5 agents).
- A decision needs the tool runner's `results` worker. Without it, control-api answers 503 after its wait.

## Alternatives considered
- **Queue `tools`:** a decision could wait minutes behind four sandbox attempts, past control-api's wait. Rejected.
- **The rules in control-api:** it cannot read the level without opening the tenant DB. Running a read first and then
  the write would race with another person's decision. Rejected: the transaction that stores the decision applies
  the rules.
- **The control worker:** it reads tenant DBs for the assessment (the DRP) and does not write `results`. Writing
  results stays with the worker that already writes them.
- **Undoing a decision:** decisions are append-only by design (schema 0014), and a decision is an audit fact.
  Changing one's mind is a comment.

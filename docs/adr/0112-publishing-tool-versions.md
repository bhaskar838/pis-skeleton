# ADR-0112: Publishing tool versions
- Status: Accepted (P3-T2b2b). Amends ADR-0089 §1 (which versions run), ADR-0092 (which version the assessment reads,
  and what asks for every assessment), ADR-0093 §5 (the pin's release) and ADR-0111 §5 (a rejection asks nothing).
  P3-T2b3 adds the M-09 page
- Date: 2026-12-16
- Spec references: §7.2 (the registry); M-09 ("contract-test result, assignment thresholds, rollout/retire"); §7.8
  ("The engine team must pass this before handing over a tool"); Phase 3 plan P3-T2b ("rollout and retire")

## Context
Until now an imported version was offered, activated and run as soon as staff imported it. ADR-0089 called this
interim: "until P3-T2b publishes versions, `imported` and `published` versions may run". ADR-0111 now runs the
contract test on every import. Nothing yet stops a version from reaching organisations before its report says it
passed, or makes reaching them a decision staff take.

## Decision

### 1. Publishing
`POST /v1/admin/registry/tools/{tool_id}/versions/{version}/publish` (`platform:tools:write`, staff ops and admins)
publishes a version: its status becomes `published` and `published_at` is set.

What may be published:
- An `imported` version with a contract-test report that passed, and nothing else.
- No report yet, or a failed one: 409 `contract-test-not-passed`.
- A rejected or retired version: 409 `version-rejected` or `version-retired`.
- A version published already: answers 200 and changes nothing.

What publishing does:
- The tool's `latest_version` becomes its newest published release (never a pre-release).
- It is audited in the platform chain as `tool.version_published`, with the digest and the suite version that
  passed.
- It asks for every organisation's assessment and schedules (ADR-0092 §6, ADR-0103).

This is M-09's "rollout": one step, for every organisation at once. A staged rollout (some organisations first)
would need a per-organisation rule that the plan does not ask for.

### 2. Testing again
`POST .../versions/{version}/contract-test` (`platform:tools:write`) starts `ContractTestWorkflow` again and
answers 202 with the workflow's ID.

When staff use it:
- a version whose test never reported (Temporal was unreachable at import, or every attempt of a case failed);
- a published version, to test it against this release's fixtures.

How it works:
- Each request gets an ID of its own: `wf:contract-test:<tool>@<version>:<random>`. A workflow ID that ran once is
  never started again.
- It is audited as `tool.contract_test_requested` once started.
- A rejected or retired version is never tested again (409).
- When Temporal cannot be reached, it answers 503 `workflows-unavailable` and audits nothing.

The new report is kept with the version as ADR-0111 §5 says. A failing report rejects an imported version. It never
changes a published one: staff read it and may retire that version.

### 3. Only published versions reach organisations
- **Runs**: the runs route (`tool_runs.RUNNABLE`) and the tool runner's `tools.prepare` take `published` versions
  only. A named version that is only imported answers 404, as an unknown one does.
- **Activation pins and schedules**: the pinned minor's newest published release.
- **Assessment and marketplace**: each active tool's newest published release.
- **Importing** asks for no assessment, since an imported version is offered to no one.
- **Contract test**: rejecting an imported version asks for nothing either.
- **Retiring** still asks, since it may retire a published version.

## Consequences
- Every version organisations see has passed the contract test in this deployment's sandbox. A person on staff
  decided it was rolled out, and that is in the audit chain.
- Importing becomes two steps for staff: import, then publish once the report is in. M-09 (P3-T2b3) shows the
  report and offers the button.
- Deployments that already hold imported versions (dev stacks) stop offering and running them until staff publish
  them. Each needs a passing report first: test it again (§2), then publish.
- Tests that need a runnable or assessable version publish it through the route, after keeping a passing report
  (`control_api.testing.publish`).

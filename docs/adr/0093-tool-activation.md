# ADR-0093: Tool activation and version pinning
- Status: Accepted (P3-T6a). Amended by ADR-0112 (P3-T2b2b): the pin's release is its newest published one; an
  imported version is never taken
- Date: 2026-12-13
- Spec references: §7.4, §11.1 (T-01, T-04), §15; Phase 3 plan D8, P3-T6; ADR-0011, ADR-0085, ADR-0089, ADR-0092

## Context
The assessment (ADR-0091, ADR-0092) says which tools suit a business: primary, secondary, locked or not relevant.
A person then picks tools for the organisation's toolkit. §7.4 limits the plan to a number of primary tools and
treats every other tool as a paid add-on. Plan D8 says activation pins a minor version: patches apply on their own,
and a major version needs re-activation. Until P8, plans and billing do not exist.

P3-T6 is split in two:
- **T6a** (this ADR): activation. It covers the `tool_activation` table, the routes, the tiers and the pin.
- **T6b**: entitlements. It covers `can_run` with its reasons, the Redis cache, the runner's check and sandbox
  minutes.

## Decision

### 1. `tool_activation` (Control migration 0016)
- One row per organisation and tool (`UNIQUE (org_id, tool_id)`). Its columns:
  - `tier` (`PRIMARY` or `ADDON`);
  - `pinned_version` (a minor such as `1.4`, checked by pattern);
  - `status` (`active` or `paused`);
  - `schedule` (a JSON object or null, for P3-T7d);
  - the `recommendation_version` the activation followed;
  - `activated_by`, `activated_at` and `updated_at`.
- RLS scopes the rows to the organisation. The app role may `SELECT`, `INSERT` and `UPDATE`, but never `DELETE`.
  A tool that leaves the toolkit will change status, so its row and its audit history stay.
- The row holds no tenant data, only registry IDs, a version and who acted.

### 2. What a person may activate
`POST /v1/toolkit/activate {tool_id}` follows the organisation's **latest** recommendation version:

| The tool in the latest version | Result |
|---|---|
| `primary` | Activated as `PRIMARY`, if the organisation still has a free primary place |
| `secondary` | Activated as `ADDON`, if add-ons are free (§4) |
| `locked` | 409 `tool-locked`: the tool needs data first, and the recommendation says which |
| `not_relevant` | 409 `tool-not-relevant` |
| absent | 404 `not-found` |

Other refusals:
- 409 `no-recommendation` before the first assessment.
- 409 `org-not-active` before provisioning finishes.
- 409 `primary-cap-reached` when the cap is full.
- 409 `addon-not-available` when add-ons are not free.
- 422 for a malformed tool ID.

A primary candidate beyond the plan's top K is `secondary` in the recommendation (ADR-0091), so it is activated as an
add-on. The tier is decided when the tool is activated. A later assessment does not move a tool between tiers:
activating the tool again does that, under the same rules.

### 3. The primary cap
- The cap is the panel's `engine_bay.primary_tool_cap` (5), the value the assessment uses for its top K
  (ADR-0092 §2), until P8 gives each plan its own.
- Every `PRIMARY` row counts against the cap, active or paused: pausing a tool does not free its place.
- The check reads the cap in force now. A cap lowered below what an organisation holds removes nothing, but no new
  primary tool can be activated until the count is under the cap again.
- Activations are serialised per organisation by a transaction advisory lock (`activation:<org>`), so two requests
  cannot both take the last place.

### 4. Add-ons are free until billing
- The panel setting `engine_bay.addons_free` (boolean) decides whether `ADDON` activations are allowed.
- When neither the panel nor the environment sets it, it follows the environment: on in `local` and `ci`, and off in
  `staging` and `prod`, where nothing can yet be bought.
- P8 replaces the setting with the plan's add-on purchases.

### 5. The pin
- An activation pins the minor of the version the recommendation assessed: `1.4` for `1.4.2`. A pre-release is never
  assessed, so it is never pinned.
- The version a run uses is the pinned minor's newest **published** release, or else its newest **imported** one. This
  is the choice runs already make (ADR-0089), applied within the minor.
- A new patch (`1.4.3`) applies on its own.
- A new minor (`1.5.0`) or major (`2.0.0`) is taken only when a person activates the tool again. That moves the pin to
  whatever the latest recommendation assessed. D8 names only majors; the reading that new minors also wait is
  P3-Q8.
- `GET /v1/toolkit/activations` returns, for each tool:
  - its pin;
  - the version a run would use now, or null when the minor has no release left (for example, all retired by
    P3-T2b).

### 6. Repeating an activation
- Activating a tool again with the same pin and tier, while it is active, changes nothing and answers 200.
- Activating with a new pin or tier, or reactivating a paused tool, updates the row and answers 200.
- A new activation answers 201.
- Every change is audited in the organisation's chain as `tool.activated`, with:
  - the pin, the tier and the recommendation version;
  - the previous pin, tier and status (null for a first activation).
- Nothing is audited when nothing changed.

### 7. Routes
| Route | Permission | Roles | Answers |
|---|---|---|---|
| `POST /v1/toolkit/activate` | `tools:manage` | owner, admin | The activation (201 or 200), or a refusal from §2 |
| `GET /v1/toolkit/activations` | `tools:read` | owner, admin, data manager, analyst | The activations by tool ID, the cap, the primary places used and whether add-ons are free |

- Both routes act only on the caller's organisation, and the isolation suite attacks both.
- Another organisation's tool activation is invisible. Claiming another organisation's ID in a request answers 404.

### 8. What T6b adds
ADR-0094 adds the entitlement check:
- `can_run(tenant, tool, version)`, which denies a run when the tool is not activated, when its activation is
  paused, or when the version is outside the pin;
- a Redis cache that forgets an organisation's decisions when its activations change;
- the check in the runs route and in the runner;
- the pinned release for a run that names no version;
- counting each organisation's sandbox minutes. Spending them is P3-T7d's quota.

## Consequences
- A toolkit follows the recommendation at the moment a person acts. A later assessment that locks a tool leaves it
  activated; T6b's `can_run` and the tool's own `InsufficientData` exit decide whether a run makes sense.
- A tool author who must reach every organisation at once ships a patch. A minor or major waits for each organisation
  to activate again, which T-04 can offer as an update.
- Paused activations hold their primary place, so an organisation whose places are all taken cannot swap one primary
  tool for another. Neither §7.4 nor T-04 has a way to end an activation. That is P3-Q9, which proposes an `ended`
  status that frees the place and keeps the row.
- Plans (P8) replace two panel values, the primary cap and `addons_free`, and leave the table as it is.

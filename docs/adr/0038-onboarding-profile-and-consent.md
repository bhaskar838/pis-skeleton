# ADR-0038: Onboarding: business profile and consent
- Status: Accepted (P1-T12b1)
- Date: 2026-12-06
- Spec references: §1 P8 ("Consent is captured per source and per processing purpose (including LLM processing)"),
  §7.3 (Business Profile as an input of the Assessment Engine: "industry (NAICS-like taxonomy with Indian SME
  verticals), business model, B2B/B2C, size band, locations, channels, goals"), §8.6 (`llm_processing: masked
  (default) | off | self_hosted_only`), §8.7 (consent records per source and per purpose, versioned; retention
  policies per zone), §9.2 O-01 and O-04, §11 `consent_record`, §17.1 (`consent_record_id` in the Ingestion Manifest);
  ADR-0011 (panel settings), ADR-0017 (the manifest), ADR-0036 and ADR-0037 (e-mail-in and SFTP refusals);
  OPEN_QUESTIONS Q7 (retention)

## Context
Phase 1 lets a business send its data. Before it does, two things are owed. DCS needs to know what kind of business
it is: Phase 3's Assessment Engine recommends tools from the profile, and tool manifests name the industries they are
core for. The owner must agree to how the data is processed: the data processing agreement (DPA), whether an LLM may
see masked samples, and how long originals are kept. Each ingestion's manifest has to point at the consent it ran
under.

Until now the profile was free text edited in G-01 (an "industry" of "Fitness" cannot be matched against a tool
manifest), and nothing recorded consent: `consent_record_id` was always null.

## Decision
### 1. Business Profile v1 is a contract
`contracts/business_profile.v1.json` (strict JSON Schema, copied into `dcs_contracts` like the manifest) defines the
profile and its vocabularies: 63 industries in 14 groups (NAICS-like, with the verticals Indian SMEs run: kirana,
FMCG distribution, coaching centres, cloud kitchens, CA practices and so on; each carries its nearest NAICS 2022 code),
10 business models, 9 sales channels, 12 goals (at most 5 chosen), customer type, size band, locations, currency,
fiscal-year start and time zone. Codes are stable and are what tool manifests will reference; labels can be reworded
without a new version. Every field is optional, so a half-done profile can be saved.

control-api validates `PATCH /v1/orgs/{id}/profile` against the contract (the time zone also against the IANA list)
and serves the vocabularies, with labels and groups, at `GET /v1/business-profile/options` for the pickers. The G-01
form and O-01 share one form component; the free-text fields are gone. `channels` is new (§7.3 lists it).

### 2. Onboarding: profile, then consent, then the upload centre
A new organisation lands on O-01 (`/onboarding/profile`), then O-04 (`/onboarding/consent`), then S-05. The profile can
be skipped and finished later; consent cannot be skipped by anyone who wants to send files (§4). Until both are done,
home lists them under "Needs your attention", and the upload centre explains why files are refused. O-01 needs `org:write` (owner, admin); O-04 needs `governance:write` (owners
only, §8.3: "data governance"). Other members see what was chosen, read-only, and are told who can change it.

### 3. Consent records, one per purpose, versioned
Three purposes in Phase 1, each a `consent_record` row for the organisation (`source_id` null; per-source consent
arrives with channels that need it, such as message bodies for e-mail sources):

| Purpose | Details | Default offered |
|---|---|---|
| `data_processing` | the DPA accepted: `{dpa_version, dpa_url}` | not accepted |
| `llm_processing` | `{mode: masked \| off \| self_hosted_only}` | `masked` (§8.6) |
| `retention` | `{landing_days: null \| 90 \| 365}`: how long originals are kept after a successful parse; null = until the organisation deletes them | null |

`version` is the DPA version in force when the record was made. `PUT /v1/consent` (owners) saves all three at once:
the `data_processing` record changes when the DPA version does, the other two when the choice does. A change revokes
the active record (`revoked_at`, `revoked_by`) and inserts a new one, so the table is the history; nothing is updated
in place or deleted. Unchanged purposes are left alone, so saving the same form twice writes nothing, and accepting a
new DPA version keeps the LLM and retention records as they were. Each change is audited (`consent.granted`, `consent.revoked`,
with purpose and version, never more). `GET /v1/consent` (`org:read`: every member may see what the organisation
agreed to) returns the active records, the DPA in force and whether an owner needs to act.

The DPA's version and link are operator-owned: panel settings `body.dpa_version` (default `2026-12-01`) and
`body.dpa_url` (optional). The DPA text itself is a legal document outside the code (SPEC §16: legal review before
launch).

### 4. No files without an accepted DPA
An organisation without an active `data_processing` record cannot send files: `POST /v1/uploads` answers 409
`consent-required`; e-mail-in refuses the message with reason `consent-required` (checked after `org-not-active`,
counted on the address and bounced like the other refusals); the SFTP gateway's `open` gets 409 `consent-required` and
the client sees "permission denied" with the reason. Forcing a duplicate through is refused the same way. Setting up
the channels (an e-mail address, SFTP keys) stays possible, so an owner can prepare them and accept later.

A new DPA version does **not** stop data that is already flowing: an organisation keeps working under the version it
accepted, and its owners are asked, in O-04 and on home, to review and accept the new one. Stopping every tenant's
pipelines because the operator changed a version number would be worse than the problem it guards against; the DPA
itself says how changes take effect.

### 5. The manifest names the consent it ran under
`ingest.manifest` sets `consent_record_id` to the ID of the organisation's `data_processing` record that was active
when the run started (`granted_at` ≤ run start, and not revoked before it). Using the run's start, not "now", keeps the
manifest's bytes identical on a retry (ADR-0017). A run that started before any consent existed (only possible for
files sent before this change) keeps null, which the contract allows. The ID is the record's UUID; the SPEC's `cr_…`
example is illustrative and the contract only limits the length.

### 6. Stored now, applied later
- **LLM mode:** nothing in Phase 1 sends data to an LLM. Mapping (Phase 2) is the first user, and it must read the
  mode from the active `llm_processing` record before every call (`off` = rules and templates only).
- **Retention:** nothing is purged yet: Q7 is open and the Object Lock period (`wheels.raw_lock_days`) is a floor no
  choice can go below. O-04 says so plainly next to the choice; the purge job (Phase 8, G-05) will apply the stored
  preference.

## Consequences
- The test harness's sign-up accepts the DPA by default (a `consent=False` switch tests the refusals), so existing
  tests keep their meaning.
- Existing organisations in a dev database have no consent: their owners are sent to O-04 the first time they open the
  upload centre.
- Changing an industry code, adding a field or removing a goal is a new contract version with an ADR (contracts/README).

## Alternatives considered
- **Free-text industry with keyword matching:** unreliable for tool relevance and impossible to keep consistent across
  tool manifests.
- **One consent row holding everything:** loses the per-purpose history §8.7 asks for; a change to the LLM mode would
  look like a new DPA acceptance.
- **Blocking every tenant when the DPA version changes:** see §4.
- **Consent enforced only in the web app:** e-mail-in and SFTP do not pass through it.

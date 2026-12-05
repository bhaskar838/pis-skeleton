# Open Questions

Rule (SPEC §0.1.6): when the spec is ambiguous about a contract, a security boundary or data retention, record the
question here and apply the **conservative default** until a human answers.

Status values: **resolved** = decision in force · **proposed** = builder recommendation, founder to confirm before the
phase that needs it · **open** = founder decision, nothing built depends on it yet.

On 2026-11-06 the founder asked the builder to settle the engineering and security questions (Q1–Q8, F5). On
2026-11-11 the founder answered F1, F3, F4, F6 and revised Q3, Q5 and Q7. Founder principle (ADR-0011): every value
DCS staff decide is editable from the admin console.

## Founder decisions (SPEC §16)

| # | Question | Decision / current default | Needed by | Status |
|---|---|---|---|---|
| F1 | Plan tiers: Primary tools per tier, add-on price bands (INR / GBP / USD)? | **Founder:** prices are set by staff in the admin console (Trims & options, M-10), not in code. Actual amounts are entered there when billing ships | P8 | resolved (amounts: set in panel) |
| F2 | Default LLM provider for mapping; self-hosted model at launch? | **Founder (2026-11-11):** a cheap and strong model on Amazon Bedrock; no self-hosted model. Default **Claude Haiku 5.5** (`anthropic.claude-haiku-5-5`, effort `medium`): Anthropic's low-cost tier for classification/extraction, structured outputs and prompt caching supported on Bedrock (list price $0.10 / $0.50 per MTok in/out; Bedrock bills its own rates). Both are panel settings (Fuel lines → `fuel_lines.mapping_model`, `fuel_lines.mapping_effort`); `anthropic.claude-sonnet-5-5` is the upgrade if the P2 mapping evaluation needs it. **Before P2:** confirm with `aws bedrock list-foundation-models` that the model is served in `ap-south-1` and `eu-west-2`, and that any inference profile used keeps data inside India / Europe (Bedrock has no `inference_geo`). Refusals (no server-side fallback on Haiku) go to human review. Dev and CI keep the fake provider. | P2 start | resolved |
| F3 | Is concierge onboarding paid or included for some tiers? | **Founder:** free at the start; editable in the panel (setting `trims.concierge_onboarding`) | P6 | resolved |
| F4 | Launch regions: India + UK simultaneously, or India first? | **Founder:** India and Europe first. `ap-south-1` and `eu-west-2` active; sign-up enabled for India and legal Europe (ADR-0012); more countries are switched on in the panel | P9 | resolved |
| F5 | Does the Engine need a precomputed feature store? | **No** for the exoskeleton: Engine tools compute their own features (spec default). If the Engine team needs one, it goes through `ENGINE_BACKLOG.md` | — | resolved |
| F6 | Product naming of the exoskeleton (codename `EXO`)? | **Founder:** "DCS-PIS" for now; final name later; editable in the panel (setting `body.product_name`) | P9 | resolved (final name later) |

## Phase 0 questions (raised by the builder)

| # | Area | Question | Decision | Status |
|---|---|---|---|---|
| Q1 | Security boundary | How is the "active org" carried on API calls? The spec says it comes from the session, never the body. | The web app sends `X-DCS-Org`; **every** request re-checks an *active* membership for (user, org) in the Control DB. Unknown or non-member org → 404, so org IDs cannot be probed. | resolved |
| Q2 | Security boundary | Does the Admin role get billing write access? §8.3 lists billing only under Owner. | No. Admin gets `billing:read` only; `billing:write` is Owner + Billing role (least privilege, matches §8.3). | resolved |
| Q3 | Data residency | Which region do countries outside India/UK/EU map to? | **Founder (2026-11-11):** nearest AWS region, with as few regions as possible. Four regions cover the world: Mumbai `ap-south-1`, London `eu-west-2`, N. Virginia `us-east-1`, Singapore `ap-southeast-1` (ADR-0012). Places legally in the EU/UK always map to London. The map lives in the Control DB and is edited in the panel; a tenant's region is immutable after sign-up. | resolved |
| Q4 | Security boundary | Must an invite be accepted by a login whose email matches the invited address? | Yes. Emails compared case-insensitively; a mismatch is rejected and audited. Invites expire after 7 days and are single-use. | resolved |
| Q5 | Security boundary | How is MFA "mandatory for Owner and Admin" enforced, given org roles live in the Control DB and not in Keycloak? | control-api and data-api reject owner/admin (and all staff) requests whose token lacks an MFA authentication (`acr` = `mfa` level or `amr` contains `otp`/`webauthn`) with problem type `mfa-required`; the web app sends the user to A-04 (Keycloak step-up with `acr_values=mfa`). **Founder (2026-11-11):** always on in every environment, including local and CI, so testing is production-level. There is no switch. | resolved |
| Q6 | Data retention | Deprovision waiting period for the tenant CMK (KMS allows 7–30 days). | 30 days by default; staff may choose 7–30 in M-03 (validated by the API). | resolved |
| Q7 | Data retention | Audit events of a deprovisioned tenant: keep or delete? | **Keep** (append-only, no FK to `org`), so a deprovisioning stays provable. **Founder (2026-11-11):** the retention period is decided after the whole app is complete (with legal review under DPDP Act / UK GDPR, §16). Until then nothing is purged. | resolved (period: after app completion) |
| Q8 | Tooling | MinIO community images are no longer published. Which S3-compatible store for local/CI? | RustFS (Apache-2.0) in docker-compose and testcontainers; production stays on AWS S3 with Object Lock. Swappable via `DCS_TEST_S3_IMAGE` / compose `s3` service. | resolved |

## Phase 1 questions

| # | Area | Question | Decision | Status |
|---|---|---|---|---|
| P1-Q1 | Licensing | Which SQL Server edition restores customer `.bak` / `.bacpac` files? The spec suggests Developer, whose licence forbids production use. | **Founder (2026-12-03):** SQL Server **Express** (free, production use allowed, 10 GB per database). Larger backups go to the concierge queue with a clear message (ADR-0013). | resolved |
| P1-Q2 | Infrastructure | Which domain receives e-mail-in (`<tenant>.<token>@<domain>`)? | **Founder (2026-12-03):** a local domain for now (`in.dcs.local`, panel setting `wheels.email_in_domain`). A real domain with MX records is needed before staging (P9); it is entered in the panel, no code change. | resolved (real domain before staging) |
| P1-Q3 | Security boundary | clamd scans at most ~500 MB per stream (2 GB engine limit), uploads reach 20 GB. Scan big files in pieces, or refuse them? | Files above 512 MiB are scanned as segments that overlap by 1 MiB; byte signatures and embedded archives are still found, whole-file structure checks are not (ADR-0015). The run records how many segments were used. The stricter alternative, quarantining anything above 512 MiB, is a small change if preferred. | proposed |
| P1-Q4 | Security operations | Who is told when an upload is quarantined as malware? | Until decided: the uploader sees `MALWARE_DETECTED` in the upload centre and run detail; the signature is in the audit trail (`file.quarantined`). Proposal: an in-app + e-mail notice to the org's Owner/Admins and a staff alert in the admin console (Phase 1 milestone C). | proposed |
| P1-Q5 | Data retention | How long is each received file (landing) and its Bronze copy under compliance-mode Object Lock? A compliance lock can never be shortened. | `wheels.raw_lock_days`, default **30 days** (panel, 1–3650): short while Q7 is open, equal to the tenant-key deletion window (Q6), and a single-file erasure request stays answerable within about a month. Nothing is deleted when a lock ends; how long files are kept stays Q7 (ADR-0016). Staff can raise it in the panel; it applies to new files only. | proposed |
| P1-Q6 | Formats | Apple Numbers (`.numbers`) files: read them, or send them to the concierge? calamine cannot read them, and the only Python reader (numbers-parser) needs native snappy and protobuf code in the sandbox image. | Phase 1: `.numbers` is sniffed and quarantined as `UNSUPPORTED_FORMAT` (ADR-0020); the concierge case stub (P1-T8b) picks it up, and the upload pages (P1-T12a) can suggest exporting to `.xlsx` or CSV, which Numbers does in one step. Proposal: add a reader only if uploads show real demand. | proposed |
| P1-Q7 | Privacy | E-mail message bodies: SPEC §8.6 keeps them off by default, opt-in per source. Who may switch a source on, and what is kept: plain text only, or HTML too? | Phase 1 reads headers only: every `.eml`, `.msg` and `.mbox` gives a `messages` table of headers and attachment names, and the attachments are parsed as files (ADR-0032). No body is stored. Proposal: a per-source switch (Owner/Admin only, audited) that adds a `body` column with the plain-text part, capped in length; HTML-only bodies converted to text; never on by default; the same switch for the e-mail-in channel (P1-T9). | proposed |

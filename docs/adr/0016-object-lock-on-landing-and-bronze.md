# ADR-0016: Object Lock on landing and Bronze, per object, in every environment
- Status: Accepted
- Date: 2026-12-03
- Spec references: §3.5 (tenant prefixes), §5.7 (immutable landing zone), §8.1 step 5, Phase 1 acceptance "Landing
  objects are immutable (Object Lock in staging/prod; MinIO retention in dev)"; Phase 1 plan D10, P1-T2c;
  OPEN_QUESTIONS Q7 (retention period decided later) and Q8 (RustFS instead of MinIO); ADR-0011 (panel settings)

## Context
Received files (`tenants/<tid>/landing/`) and their Bronze copies (`tenants/<tid>/bronze/`, from P1-T3a) are the
evidence every later figure traces back to. Nobody may change or remove them early: not a bug, not a compromised
worker, not staff. S3 Object Lock in **compliance mode** gives that guarantee. Not even the account root can delete a
locked version or shorten its retention.

The same bucket also holds data that must stay deletable: tusd's `staging/` scratch objects (purged after landing and
by the sweeper, ADR-0014), `exports/`, `browser-artifacts/` and the prefix markers. A bucket-wide default retention
rule would lock those too.

Plan D10 left one question for this task: does RustFS (dev, Q8) support Object Lock? If not, dev would block deletes
with a bucket policy instead. Probes against the compose RustFS (image of 2026-11-26) showed it does:
- A bucket created with Object Lock is versioned. Object Lock can also be enabled later on an existing versioned
  bucket.
- With per-object `COMPLIANCE` retention (on `PutObject` and on `CreateMultipartUpload`, which the completed version
  inherits), deleting the version is `AccessDenied`. So is shortening the retention, switching to governance, or
  `BypassGovernanceRetention`.
- Writing the key again adds a version and leaves the locked one readable. Legal hold works too.
- Objects written without lock arguments in the same bucket delete normally.

## Decision
1. **Lock per object, never a bucket default.** The bucket has Object Lock enabled with no default rule. Every write
   to a locked zone (`LOCKED_ZONES = landing, bronze`) passes `objectstore.lock_args(mode, days)`. In compliance mode
   that means `ObjectLockMode=COMPLIANCE` and `ObjectLockRetainUntilDate = now + days`; with mode `none` it adds
   nothing. The landing copy sets the lock when the multipart upload starts. The Bronze writer (P1-T3a) must use the
   same helper.
2. **The lock period is a panel setting**: `wheels.raw_lock_days`, default **30**, from 1 to 3650 (ADR-0011). It is
   the *minimum* time a file cannot be removed. It is not how long files are kept: that is Q7, decided after the app
   is complete, and until then nothing is purged when a lock ends. A change applies to files received afterwards.
   The `file.landed` audit event records `locked_until`.
   Why 30 days by default: a compliance lock can never be shortened, so a long default would bind every early
   customer irreversibly before Q7 is decided (SPEC §0.1.6: pick less retention while a question is open). 30 days
   also matches the tenant-key deletion window (Q6). It keeps a request to erase a single file answerable within
   about the one-month period UK GDPR sets for data-subject requests (to be confirmed in the §16 legal review).
3. **The mode is deployment-owned**: `object_lock_mode` (`none` | `compliance`, listed in `DEPLOYMENT_OWNED`).
   Staging and prod **refuse to start** with anything but `compliance` (settings validation). Local compose runs
   `compliance` as well, so dev behaves like prod; unit and integration tests choose per test.
4. **Dev and CI buckets get the same Object Lock**: `objectstore.ensure_bucket(object_lock=True)` (run by
   `control-migrate` when `DCS_OBJECT_LOCK_MODE=compliance`, and by the test conftest) creates a locked, versioned
   bucket or upgrades an existing dev bucket in place. No `make reset` is needed. Prod buckets come from
   infrastructure-as-code (P9), with Object Lock enabled and no default rule.
5. **Deprovisioning** with compliance mode tags every version `dcs-deprovisioned=true` for the bucket lifecycle rule
   instead of deleting (unchanged, now covered by a test with a locked object). In prod the tenant CMK's scheduled
   deletion makes the bytes unreadable within 7 to 30 days anyway (Q6).

## Consequences
- The acceptance criterion holds in every environment with the same mechanism. The deny-delete-policy fallback from
  D10 is not needed and not built.
- Dev data in landing can no longer be removed by scripts for 30 days, unless staff set `wheels.raw_lock_days` to 1
  in the dev panel. `make reset` (deletes the volumes) still wipes everything. Dev deprovisioning leaves tagged
  objects behind because dev has no lifecycle rule.
- A file-level erasure request (P9, G-05 DSR tools) cannot delete a file inside its lock window. It is completed
  when the lock ends; the DSR tooling has to show that date (`locked_until`).
- Follow-ups for the prod IaC (P9), recorded here so they are not lost:
  - A bucket policy that denies writes to `landing/` and `bronze/` without compliance retention. Its condition-key
    behaviour on multipart uploads has to be verified on AWS first.
  - Check that every locked write carries a checksum: AWS requires `Content-MD5` or an `x-amz-checksum-*` header.
    boto3 sends a CRC32 checksum by default, but verify it in staging.
  - The lifecycle rule that expires tagged versions once their lock has ended.

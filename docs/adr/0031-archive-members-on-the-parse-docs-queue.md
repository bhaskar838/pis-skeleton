# ADR-0031: Documents and images inside archives, on the parse-docs queue
- Status: Accepted (P1-T7f)
- Date: 2026-12-05
- Spec references: §5.7 (archives: "every member is treated like a received file"), §3.5 (tenant prefixes, SSE-KMS),
  plan D3 (heavy parsers in their own image); ADR-0013 (sandbox), ADR-0016 (Object Lock), ADR-0024 (archives),
  ADR-0028 §6 (documents inside archives, for now), ADR-0030 (images)

## Context
The archive activity (`ingest.archive`, ADR-0024) runs on the ingest worker beside the main sandbox. It expands the
tree, scans and routes every member, and parses the routed members into the upload's one Bronze batch. Documents and
images are parsed elsewhere: by the parse-docs workers, beside the parse-docs sandbox, on the `parse-docs` queue
(ADR-0028, ADR-0030). Until now a document or image member was quarantined `UNSUPPORTED_FORMAT` and went to the
concierge queue (ADR-0028 §6). A zip of scanned invoices gave nothing.

The member files live on the ingest worker's disk, inside the activity's temporary directory. A parse-docs worker runs
in another container, often on another machine, so it cannot read them there. Member names must stay out of
Temporal's history (ADR-0024).

## Decision
### 1. The archive activity hands the members over
- A member whose route names a queue (today `parse-docs`: `documents` and `images`) is **handed over** (member
  outcome `handed`). The main sandbox never receives it.
- Nothing is handed over until the whole tree is expanded and clean. Malware in any member, or a crossed limit, still
  stops the upload before anything is written.
- After the other members are parsed, each handed member is written to the tenant's area of the bucket:
  `tenants/<tid>/handover/<upload id>/m000012` (the member's number, never its name):
  - encrypted with the tenant's KMS key when the deployment uses one;
  - with IDs only in its metadata (tenant, upload) and its SHA-256;
  - tagged `dcs-transient=handover`;
  - **without Object Lock.** The archive itself is the locked original in `landing/`; these copies are working
    files.
- The archive's state follows, in `handover/<upload id>/archive.json`:
  - the member list as the parse report shows it;
  - the datasets already in Bronze;
  - the scan limits;
  - for each handed member: its number, parser, sniff result, size and object key.
- The activity then returns its counts with `handed` (the number of members handed over) and `handover_key`. It
  writes no parse report: the batch is not complete.
- An archive with nothing to hand over ends as before.

### 2. The workflow sends the rest to the parse-docs queue
When `handed > 0`, the workflow runs `ingest.archive_documents` on the `parse-docs` queue (step `documents`):
- **Waiting:** like a single document, it waits up to a day for a parse-docs worker (ADR-0028). If none comes, the
  run fails and can be ingested again.
- **Limits:** 12 hours to run, heartbeats every 2 minutes, the parse retries (a sandbox that is not isolated is never
  retried).

The input carries the landed file and the state's key: IDs only.

Runs started before this change replay unchanged: their recorded archive results have no `handed`, so the new step is
never reached.

### 3. `ingest.archive_documents` finishes the batch
On the parse-docs worker:
1. **Read the state and check it** as strictly as a parse report. Every handed member's key must lie in this upload's
   handover prefix.
2. **Check the sandbox is isolated** (ADR-0013).
3. **Parse each handed member in turn.**
   - Its object streams from S3 into the parse-docs sandbox. Its SHA-256 is computed on the way and must equal the
     one recorded when it was scanned: what is parsed is what clamd passed.
   - Its datasets are numbered on from the ones already stored (`t004_…` after `t003_…`).
   - They go to Bronze with the tenant's key and the compliance lock, and the member becomes `parsed`.
   - A member its parser rejects is `quarantined` with the parser's reason, as in the archive activity.
4. **Write the parse report** of the whole batch, in the same shape as before: every member with its final outcome.
   An archive no member of which gave a dataset is quarantined with the members' shared reason, or
   `NO_TABLES_FOUND`.
5. **Return the final counts.** The workflow continues with them: manifest, register, finish, index, profile.

A retry parses every handed member again. Bronze skips parts already stored with the same SHA-256.

### 4. Clean-up
- `ingest.finish`, which every run ends with, deletes every version of `handover/<upload id>/`, whatever the outcome.
- A run that never reaches `finish` (a terminated workflow) leaves its objects tagged `dcs-transient=handover`. The
  bucket's lifecycle rule expires them after two days. That rule is part of the AWS infrastructure (Phase 2); dev has
  no lifecycle rules.

### 5. Live status
The parse-docs worker publishes `ingest.status` step `documents`. The web app shows it as "Reading documents and
images".

## Consequences
- **Workers:**
  - parse-docs workers serve a second activity;
  - the ingest worker's `ingest.finish` needs the S3 client.
- **Contracts:** `ArchiveOutcome` gains `handed` and `handover_key`, and `ArchiveDocumentsInput` is new. Both are
  parse-worker dataclasses, not contracts under `/contracts`.
- **Storage:** a `handover/` area in each tenant prefix, transient and unlocked. Deprovisioning deletes it with the
  rest of the prefix.
- **Tests:**
  - outcome counts from the member list, the state's checks, and the clean-up;
  - an archive of a CSV, a PDF, a PNG and a damaged PDF through both activities, with a stand-in parse-docs sandbox,
    then through the manifest and the tenant registry;
  - the workflow's new step and its queue.
- **Not done, and why:**
  - **Resuming a retry where it stopped:** a retry parses the handed members again. The Bronze parts are not written
    twice, but the time is spent twice. Worth doing if large archives of scans become common.
  - **Parsing documents in parallel:** one member at a time, on one parse-docs worker, as one activity.
  - **Other queues:** only `parse-docs` exists. A future queue (the restore runner, P1-T5a) would hand over the same
    way.

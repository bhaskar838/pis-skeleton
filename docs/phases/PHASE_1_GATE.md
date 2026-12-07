# Phase 1 Gate — Floor 1a: Files & Raw Zone
Date: 2026-12-07 | Commits: 4d63c3b (P1-T1a) to the P1-T16 commit | Tag: v0.1.0 (after GO) | Reviewer: founder

Plan: `docs/phases/PHASE_1_PLAN.md` (approved 2026-12-03: tusd uploads, SQL Server Express, a local e-mail-in domain).
Decisions: ADR-0013 to ADR-0040. Environment: the dev stack (`make dev-heavy`) on the build server (Oracle ARM64,
2 cores, 12 GB; Docker is off on the PC); CI on GitHub's x86 runners.

## Acceptance criteria

| # | Criterion | Status | Evidence |
|---|---|---|---|
| 1 | 100 % of corpus files parse to the expected snapshot or are quarantined with the correct reason code | ✅ (see known issues: 2 families without a fixture; 5 files checked up to their hand-over) | Messy Data Corpus v1: 125 files for the five businesses of §14.5, 16 parser families. `tests/corpus/test_corpus.py::test_the_pipeline_matches_the_snapshot_and_the_manifest` runs each through sniff → route → parse → Bronze and compares the snapshot: tables, header cells, row counts, schema hashes and a SHA-256 over every row with its locator. 98 files give tables, 5 are archives (each member checked), 14 are quarantined with their reason (`UNSUPPORTED_FORMAT` 4, `UNSAFE_XML` 2, `ARCHIVE_LIMIT_EXCEEDED` 2, `STRUCTURE_TOO_COMPLEX`, `EMPTY_FILE`, `TOO_MANY_COLUMNS`, `CORRUPT_FILE`, `NO_TABLES_FOUND`, `ENCRYPTED_FILE`), 8 are handed to the parse-docs or restore queue (the 3 bank-statement PDFs with their parse-docs output). Header detection: all 93 known headers found (100 %; target ≥ 95 %) |
| 2 | Every Bronze row traces back to the file and to its sheet/row or page/table (`__dcs_source_locator`) | ✅ | Every Bronze table has a non-nullable `__dcs_source_locator` column (`formats/bronze.py`); the manifest's `source_locator` names the file, the table's place in it and, for archives, the member (ADR-0017, ADR-0024). Corpus snapshots hash every row together with its locator. E2E `phase1.spec.ts`: a ZIP holding an xlsx, a CSV and a PDF; D-02 shows "members.xlsx in northwind_bundle.zip … Sheet Koramangala", row 1 "Sheet Koramangala, cells A3:H3"; "trainers.csv …", row 1 "Line 2"; "reports/quarterly_report.pdf …, page 1, table 1", row 1 "Page 1, table 1, row 2"; the PDF's text, row 1 "Page 1, block 1" |
| 3 | Landing objects are immutable (Object Lock in staging/prod; dev equivalent) | ✅ | ADR-0016: compliance-mode retention on every landing and Bronze object (`objectstore.lock_args`), period from the panel (`wheels.raw_lock_days`, default 30, P1-Q5); RustFS in dev honours it. `test_landing_copy_is_locked_for_the_panel_period` (delete of the locked version refused, bytes unchanged, staging purged), `test_a_file_is_parsed_in_the_sandbox_into_locked_bronze`, `test_the_manifest_describes_the_batch_and_is_locked`, `test_parts_are_uploaded_locked_and_a_retry_writes_nothing_new`, `test_production_refuses_to_start_without_object_lock` |
| 4 | A 1M-row CSV is ingested and previewable in under 3 minutes on the dev stack | ✅ | P1-T15 `tests/perf` (Playwright through the customer's pages, on the build server's stack): an 80 MB, 1,000,000-row CSV chosen in the upload centre shows its rows in D-02 in 19–23 s in every run (the last two: 20.1 s and 19.4 s) |
| 5 | Parsers run without network and as non-root (verified by test) | ✅ | `parse_sandbox/tests/test_isolation.py`: uid/gid 10001, no capabilities, `no_new_privs`, only `lo`, no outbound connection or DNS, read-only root; a crashing, memory-hungry or looping parser harms no other job (ADR-0013). The parse-docs and both restore sandboxes run the same self-check before their first job (`parse_docs/tests/test_image.py`, `restore_runner/tests/test_image.py`, `test_mssql_image.py`) |
| 6 | Every operator-owned value introduced is a panel setting or listed as deployment-owned (ADR-0011) | ✅ | 22 Wheels settings (`config/catalog.py`): upload size, concurrency and ticket lifetime, duplicate policy, archive limits (depth, entries, expanded size, ratio), raw lock days, profile full-scan rows, run retries, abandoned uploads, e-mail-in domain, size and rate, SFTP host, port, host key and rate, parsers switched off, OCR languages, documents index size. Values tied to the deployment are listed read-only in Electricals (24 in all): Object Lock, the tusd address and hook secret, clamd host, port, segment size and timeout, the parse sandbox socket and job timeout |

## Tests required by §13 P1

| Test | Where | Result |
|---|---|---|
| Each parser against corpus snapshots (golden) | `tests/corpus` + each parser's own tests in `parse_worker`, `parse_docs`, `restore_runner` | ✅ |
| Hypothesis fuzzing of CSV dialects and encodings | `tests/security/test_csv_dialects.py` | ✅ |
| Header detection ≥ 95 % on the corpus | `test_header_detection_meets_the_spec_target` | ✅ 93 of 93 (100 %) |
| Zip bomb, nested depth, `../` traversal, EICAR, malformed XLSX and PDF never crash the worker | `tests/security/test_archives.py`, `test_damaged_files.py` (Hypothesis damages corpus files of every parser family: bit flips, truncation, inserted, zeroed and repeated bytes, random bytes behind each magic number; the result is tables or a quarantine with its reason, never `PARSE_FAILED`); EICAR in `parse_worker` `test_scan.py`, `test_activities.py`, `test_workflows.py` | ✅ |
| 2 GB resumable upload, connection killed and resumed | `tests/perf`: 2 GiB CSV, offline + `ss -K` at ~31 %, Resume continues from tusd's offset, server SHA-256 = local file's, read to Ready | ✅ |
| E-mail-in with attachment; SFTP drop | `mail_in` and `sftp_gateway` integration suites | ✅ |
| Same file twice → deduplicated by checksum (force re-ingest possible) | `parse_worker` landing tests; `tests/perf` duplicate: "Already received" in 5–6 s, no second dataset | ✅ |
| Isolation: every new route classified and attacked with tenant B's IDs | `tests/isolation` | ✅ 163 |
| E2E: ZIP with xlsx + csv + pdf → all datasets in D-01, correct locators in D-02 | `tests/e2e/specs/phase1.spec.ts` | ✅ (build server; CI run 47912163349) |

## Test summary

Final run on the build server, 2026-12-07 (fast gate = CI's lint, type-check, unit and web jobs; integration =
CI's python-integration job):

unit: services 1523 ✓ (integration tests deselected) · libraries 683 ✓ (authz 468, vault 56, contracts 57 at 100 %
coverage; common 102 at 97.6 %) · web 135 ✓ · admin 25 ✓ · ui 11 ✓ · api-client 4 ✓
corpus: 131 ✓ (125 files against their snapshots, manifest checks, header detection 93/93, generator rebuild)
security: 73 ✓ (archive attacks, Hypothesis damage of every parser family, CSV dialects and encodings)
integration (testcontainers Postgres, RustFS, Temporal test server, the sandbox images): control-api 301 ✓ ·
data-api 25 ✓ · realtime-gw 12 ✓ · parse-sandbox 44 ✓ · parse-worker 1189 ✓ · restore-runner 88 ✓ · mail-in 29 ✓ ·
sftp-gateway 42 ✓ · parse-docs 88 ✓ (1818 in all) · service coverage 93 % (floor 80 %)
isolation: 163 ✓ (every new control-api and data-api route classified and attacked with another tenant's IDs)
e2e (build server's stack with `--profile heavy`): Phase 1 journey 4 ✓ (55 s) · demo script 1 ✓ (47 s) · perf 4 ✓
(P1-T15) · the Phase 0 / 0.5 journeys last ran green in CI on 0046da3 (they need a fresh stack: first staff login)
static: ruff clean; `mypy --strict` clean (205 files); `tsc --noEmit` and eslint clean in web and admin;
gitleaks full history clean with `.gitleaksignore`
CI on GitHub: run 47912163349 on 672d725 (all of Phase 1 plus a docs commit) green in all 8 jobs: security,
python-quality, python-unit, python-integration, web, keycloak-theme, images, and e2e-smoke (every journey, Phase 0
to 1, on a fresh stack with the heavy profile, its first run on GitHub). The run for c39a486 (47900846241) never
started: GitHub Actions outage

## Demo script result

Run on the build server's stack (`make dev-heavy`) with `pnpm --filter @dcs/e2e demo`
(`tests/e2e/demo/phase1.demo.ts`): a new customer signs up, accepts the DPA and chooses five files at once. No corpus
workbook has both merged headers and two tables on one sheet, so `northwind_members.xlsx` (the corpus members
workbook: two-row merged headers on three branch sheets, notes below the tables) comes with
`two_tables_one_sheet.xlsx`. All five files were Ready and all 14 datasets profiled within a minute (47 s for the
whole script, sign-up included). Screenshots: `docs/phases/assets/P1/01-upload-centre.png` to `07-invoice-fields.png`.

| File | Datasets in D-01 (rows) | D-02: where the table is | D-02: row 1 in the file |
|---|---|---|---|
| `northwind_members.xlsx` | Koramangala, Indiranagar, HSR Layout (32 each; columns "Member / Name", "Membership / Plan", … from the merged headers), cells outside tables (3) | northwind_members.xlsx, Sheet Koramangala, cells A1:H34, header rows 2 | Sheet Koramangala, cells A3:H3 |
| `two_tables_one_sheet.xlsx` | Summary (4), Summary (2) (1), Summary (3) (3) | two_tables_one_sheet.xlsx, Sheet Summary, cells F1:G2, header rows 1 | Sheet Summary, cells F2:G2 |
| `tally_daybook.xml` | vouchers (30), vouchers / ledger entries (60) | tally_daybook.xml, path voucher/ledgerentries, child table of vouchers, company Arjun Traders | Object 1, path allledgerentries[1] |
| `old_billing.mdb` | Parties (10), Bills (60), BillItems (126) | old_billing.mdb, table Bills | Row 1 |
| `scan_invoice.jpg` | fields (6), text (4) | scan_invoice.jpg, invoice or receipt fields found in the text | Page 1, line 2 |

Each D-02 page shows the profile (type, missing, distinct, range per column). The first run of the script found two
defects, both fixed in P1-T16: D-01 kept one dataset at "Profile pending" for five minutes after it was profiled
(the profile finished between rendering the page and subscribing to live events; pages now refresh once when the
subscription starts), and the table location followed Postgres jsonb's key order ("file …, cells A1:H34, Sheet …").

## Contracts changed
Two new contracts, no existing one changed (no version bump): Ingestion Manifest v1
(`contracts/ingestion_manifest.v1.json`, ADR-0017) and Business Profile v1 (`contracts/business_profile.v1.json`,
ADR-0038). OpenAPI grows: control-api uploads, sources and runs, onboarding and consent, e-mail-in, SFTP keys, Wheels
settings; data-api datasets, rows, profile and document search.

## Known issues / deferred

| Item | Detail |
|---|---|
| Two parser families without a corpus fixture (P1-T13b) | `.bak`: SQL Server's images are x86-only, the build server is ARM and Docker is off on the PC; the restore path itself is tested in CI (x86) with backups made in the image. `.pst`: no open-source writer; a real sample (redistributable) is needed. Both families are built and tested; only the corpus file is missing |
| 5 corpus files checked up to their hand-over | 3 invoice scans, a Word proposal and a MySQL dump go to the parse-docs or restore queue; the harness checks the route, not their tables (the 3 PDFs do have their parse-docs output in the snapshot). Their parsers are covered by the parse-docs and restore suites' own fixtures, and the demo reads `invoice_scan_001.jpg` end to end. Follow-up: snapshot their parse output too |
| CI e2e job now starts the heavy profile | The Phase 1 journey needs parse-docs (image about 4.6 GB). The job frees disk space first; first GitHub run green (47912163349) |
| CI `security` job red since the Milestone C push (0046da3) | gitleaks flagged a stub "private key" in the SFTP card's test and the base32 alphabet of e-mail-in tokens. Both checked and pinned in `.gitleaksignore` (fingerprints per commit); the full-history scan is clean with it |
| Open questions still "proposed" | P1-Q3 (big files scanned in segments), P1-Q4 (who hears of malware), P1-Q5 (lock period, default 30 days), P1-Q6 (`.numbers`), P1-Q7 (e-mail bodies), P1-Q8 (copybook per source), P1-Q9 (restore sandbox instead of DinD, ADR-0034), P1-Q10 (T-SQL scripts), P1-Q11 (CSV datasets all named `data`). Each runs on its documented interim answer |
| Library bugs worked around, not reported upstream | ReadStat (crash on a damaged SPSS dictionary), calamine (an XLS sheet announcing more cells than XLS allows), Arrow IPC (allocates a damaged message length before checking it): each guarded in our code (P1-T14). Reporting upstream waits for the founder's OK |
| Dev stack: Object-Locked test data | 78 object versions (8.5 GB) from the perf, E2E and demo customers on the build server's stack stay locked until 2027-01-06 (30-day compliance lock); `make reset` cannot remove them before then |
| Build server: dev stack ports bound to 0.0.0.0 | Docker's `"ip": "127.0.0.1"` default is not applied to the published ports; Oracle's network rules block them from outside (probe from the PC got no answer). A DOCKER-USER drop rule is offered as defence in depth |

## Go / No-Go: ☒ GO ☐ NO-GO   — signed: founder (BHASKAR2411), 2026-12-08 ("close phase 1", given in the build chat after green CI: run 47912163349 on 672d725; recorded by the builder)

Builder's assessment: all six acceptance criteria are met with test evidence, and every test §13 asks for exists and passes on the build server. Open before GO: the two corpus fixtures (`.bak`, `.pst`) that need your decision or a sample, nine proposed questions running on interim answers, and a CI run on GitHub after the push (the e2e job builds the parse-docs image for the first time). The E2E and demo found three real defects (CSP blocked uploads, P1-T15; stale live pages and the table location order, P1-T16), all fixed with tests.

At GO: the CI run is green (above). The `.bak` and `.pst` fixtures and the nine proposed questions carry over as open
items (`docs/OPEN_QUESTIONS.md`).

# Phase 1 Plan — Floor 1a: Files & Raw Zone

Spec references: §0, §2 (P1 "unknown in, known out", P3 "raw is immutable"), §3.3–3.5, §5.1, §5.7, §5.12, §8 (malicious
files), §9 (O-01, O-04, S-01, S-05, S-08, S-09, D-01, D-02), §10.1–10.2, §11.1–11.2, §13 Phase 1, §14.5, §17.1.
Founder rules in force: ADR-0011 (every operator-owned value is a panel setting), MFA always on, ADR-0012 regions.

**Objective:** any file in any supported format becomes immutable raw data plus registered, previewable raw datasets,
traceable back to the cell or page.

**Out of scope:** semantic mapping (P2), cloud-drive pickers (P4, need OAuth), Bridge folder watch (P5), LLM-assisted
invoice extraction (P2 proposes, P1 only OCRs and stores key-value candidates).

**Status: approved by the founder (BHASKAR2411) on 2026-12-03: "Phase 1 plan approved, use Express and local domain".**
D5 confirmed (SQL Server Express). E-mail-in uses a local domain until the founder chooses a real one (question 2).

## 1. Architecture decisions (approve or change)

| # | Decision | Why | Alternative |
|---|---|---|---|
| D1 | **Uploads through a `tusd` sidecar** (official Go tus server) writing to an S3 *staging* prefix. The browser gets a short-lived, single-use **upload ticket** from control-api (scoped to org + source, 15 min) and sends it to tusd; tusd's pre-create hook asks control-api to validate it and to enforce the size limit; the post-finish hook starts `IngestFileWorkflow`. The workflow copies staging → tenant `landing/` (computing SHA-256 on the way) and deletes the staging object. | Access tokens never reach the browser (as in P0). Resumable uploads of up to 20 GB need a mature tus server; Python tus servers are not. Only the workflow ever writes `landing/`. | tus inside control-api; uploads proxied through Next.js (20 GB through the web server) |
| D2 | **Parsers run in a separate `parse-sandbox` container with no network** (`network_mode: none`, non-root uid 10001, read-only root FS, `cap_drop: ALL`, `no-new-privileges`, memory/PID/CPU limits, tmpfs scratch). `parse-worker` (Temporal queue `ingest`: `IngestFileWorkflow` and its I/O activities) does S3 and DB I/O and hands each file to the sandbox over a Unix socket on a shared volume; the sandbox returns Arrow/Parquet files plus locators. | §8: "sandboxed parsers (non-root, seccomp, no network)". A crash or exploit in a parser cannot reach S3, the DB or the internet. Testable ("parsers run without network and as non-root"). | Subprocess with `unshare -n` (needs extra privileges inside Docker) |
| D3 | **Documents and OCR get their own image** (`parse-docs`, queue `parse-docs`): Docling + pdfplumber + Tesseract (eng + hin). Same sandbox rules. | Docling pulls PyTorch and models (several GB); keeping it out of the main parser image keeps that image small and fast to scale. | One big image |
| D4 | **Ephemeral restore runner** for `.sql` / `.dump` / `.bak` / `.bacpac` (ADR-0013): each restore starts a throw-away database container on an internal network with **no egress**, exports every table to Parquet, then destroys it. Dev/CI: a dedicated rootless Docker-in-Docker `restore-runner` service (no host Docker socket). Staging/prod: Kubernetes Jobs (IaC in P9). | §5.7, P1-T5. Never restore untrusted dumps into a shared database. | Parsing SQL text without restoring (breaks on real dumps) |
| D5 | **MSSQL backups restore into SQL Server *Express*** (free, production use allowed, 10 GB per database). Larger backups go to the concierge queue with a clear message. | The spec suggests Developer edition, whose licence forbids production use; restoring customer backups to extract data is production use. **Founder confirmed Express (2026-12-03)**; recorded in ADR-0013. | Developer edition (licence risk); paid Standard edition |
| D6 | **SFTP through our own `sftp-gateway`** (asyncssh, EPL-2.0): key-only login, one virtual chroot per tenant, uploads stream to the tenant staging prefix and start `IngestFileWorkflow` on close. Keys are managed by the tenant in S-05. AWS Transfer Family stays an option for prod. | Avoids AGPL (SFTPGo) and host OpenSSH chroot setups; same code in dev and prod. | SFTPGo; AWS Transfer Family only |
| D7 | **E-mail-in behind an `InboundMail` adapter**: prod = SES receipt rule → raw MIME in S3 → SQS → worker; dev/CI = a small `mail-in` SMTP service (aiosmtpd) that writes the raw MIME to the same S3 prefix. Address `<tenant>.<token>@<inbound domain>`, per-tenant sender allowlist; attachments enter the normal pipeline. The inbound domain is a panel setting. | Same pipeline code in every environment; the dev path is testable without AWS. | Polling Mailpit's API in dev |
| D8 | **Bronze keeps values as received** (text columns) plus `__dcs_row_number` and `__dcs_source_locator`; inferred types live in the profile, not in Bronze. Layout `tenants/<tid>/bronze/<source>/<dataset>/batch=<id>/part-*.parquet`. | §2 P1 "unknown in, known out": meaning is added in Floor 2. Re-typing never needs a re-parse. | Typed Bronze |
| D9 | **data-api reads Bronze** (refined by ADR-0021: pyarrow ranged reads for rows, sandboxed DuckDB for profiles, no httpfs) using credentials scoped to the tenant prefix (prod: STS session policy per tenant; dev: shared local creds). Row preview pages by `__dcs_row_number` cursor. | §3.3 / §4 (DuckDB + Polars), no warehouse. | Copying Bronze into Postgres |
| D10 | **Object Lock on `landing/` and `bronze/`**: compliance mode in staging/prod. Dev uses RustFS (Q8); its Object Lock/retention support is verified in P1-T2c, and if it is missing, dev enforces immutability with a deny-delete bucket policy and the gap is recorded. **Verified (P1-T2c): RustFS supports it fully; dev uses the same per-object compliance lock, no fallback (ADR-0016).** | Acceptance criterion "landing objects are immutable". | — |

New ADRs: **ADR-0013** (parse sandbox, docs image, restore runner, MSSQL edition), **ADR-0014** (tusd + upload tickets),
**ADR-0015** (segmented virus scan, sniffing without libmagic), **ADR-0016** (per-object Object Lock on landing and
Bronze in every environment), **ADR-0017** (Ingestion Manifest v1 and how contracts change), **ADR-0018** (registration on
the control worker, canary-first tenant schema upgrades), **ADR-0019** (delimited parsing rules, parse-time
quarantine table), **ADR-0020** (spreadsheet parsing: islands, header rows, merged cells, formulas), **ADR-0021** (dataset profiles and Bronze reads; refines D9: no httpfs),
**ADR-0022** (structured data parsing: JSON, NDJSON, YAML and XML as related tables),
**ADR-0023** (typed files: columnar, statistical and SQLite parsing; declared types as Bronze metadata),
**ADR-0024** (archive expansion: one batch per upload, expansion in the sandbox, tree-wide bomb limits).
New contract: **`contracts/ingestion_manifest.v1.json`** (first versioned contract, §17.1).

## 2. Control-panel settings this phase adds (ADR-0011)

Wheels section: max upload size (default 20 GB), concurrent uploads per tenant, archive limits (depth 5, ratio 100:1,
10 000 entries, 50 GB expanded), parser families on/off (off = quarantine with reason), OCR languages (eng, hin),
e-mail-in domain and max message size, SFTP host/port shown to tenants, duplicate-upload policy. Virus scanning is
always on (security floor, not a switch). Per-tenant inputs (sender allowlist, SFTP keys) are edited by the tenant in
S-05. Landing/Bronze retention follows OPEN_QUESTIONS Q7 (decided later; nothing is purged meanwhile); the
Object Lock period is `wheels.raw_lock_days` (default 30, P1-Q5).

## 3. Tasks (each ≤ 1 day)

Milestone A builds a thin vertical slice first (upload an XLSX → see datasets with locators), then B–D widen it.

| ID | Task | Main files | Status |
|---|---|---|---|
| **A — vertical slice** ||||
| P1-T1a | Control DB migration 0003: `source`, `sync_run`, `upload` (ticket, staging key, checksum, status), `consent_record`, `inbound_address`, `sftp_key`, `concierge_case`; RLS + isolation classification | `control_api/migrations/versions/0003_*`, `models.py` | ✅ |
| P1-T1b | `tusd` sidecar in compose (S3 staging), upload tickets `POST /v1/uploads`, pre-create / post-finish hooks (`/internal/tus/hooks`, shared secret), limits from the panel. ADR-0014: the key travels in a header via a tusd file hook (tusd logs its HTTP hook URL) | `docker-compose.yml`, `routers/uploads.py`, `files.py`, `infra/tusd/` | ✅ |
| P1-T1c | Staging → landing copy with streaming SHA-256; duplicate detection by checksum (user may force re-ingest). Also (ADR-0014): delete `staging/<id>` and `staging/<id>.info` after the copy; sweeper expires stale `ticketed` / `uploading` rows and their staging objects. Panel: `wheels.duplicate_upload_policy` | `parse_worker/landing.py`, `POST /v1/uploads/{id}/reingest` | ✅ |
| P1-T2a | `IngestFileWorkflow` skeleton: begin → land (T1c) → scan → sniff → route → parse → bronze → manifest → register → `ingestion.batch.committed`; retries, quarantine path, live status over realtime-gw. Worker process + compose service; Temporal schedule for `ingest.sweep_stale_uploads`, which also re-starts uploads stuck in `uploaded`. Until T2b/T3a slot in, `ingest.route` quarantines every file (`UNSUPPORTED_FORMAT`), so nothing is parsed unscanned. Panel: `wheels.abandoned_upload_hours` | `services/parse_worker/` | ✅ |
| P1-T2b | ClamAV INSTREAM scan + magic-byte sniffing, OOXML/ODF/OLE2/zip disambiguation. ADR-0015: files above one segment (512 MiB) are scanned as 1 MiB-overlapping segments; limit alerts recorded, any other signature → `MALWARE_DETECTED`; pure-Python sniffing instead of libmagic (same answer on every platform); empty / encrypted / corrupt get their own reason codes. Deployment-owned: `clamav_*`, worker concurrency | `parse_worker/scan.py`, `sniff.py`, `inspection.py`, `infra/clamav/clamd.env` | ✅ |
| P1-T2c | Object Lock / retention on landing + bronze (verify RustFS; fallback policy). ADR-0016: RustFS verified, so no fallback; per-object compliance retention via `objectstore.lock_args` (no bucket default, staging stays deletable); dev bucket upgraded in place by `ensure_bucket`; staging/prod refuse to start without compliance. Panel: `wheels.raw_lock_days`; deployment-owned: `object_lock_mode` | `objectstore.py`, `landing.py`, `bootstrap.py`, `docker-compose.yml` | ✅ |
| P1-T3a | `FormatParser` protocol (`detect()`, `parse()` → Arrow tables + locators), registry, Bronze Parquet writer (writes with `lock_args`, ADR-0016). `detect()` scores the sniff result only (content inspection stays in `sniff.py`; routing never reads the file); best score wins, ties go to the first registered. Tables stream as all-text Arrow batches + `__dcs_source_locator`; the writer adds dense `__dcs_row_number`, rolls parts every 1M rows (zstd), records per-part SHA-256, a dataset checksum and a schema hash. The worker-side upload re-checks the sandbox's output (names, hashes) and skips parts already stored, so retries add no locked versions | `parse_worker/formats/{base,registry,bronze}.py`, `bronze_store.py` | ✅ |
| P1-T3b | `parse-sandbox` container + Unix-socket job protocol; tests prove no network and non-root. ADR-0013: one child process per job under address-space/CPU/file-size limits; crashes, memory exhaustion and timeouts become `PARSE_FAILED` / `PARSE_TIMEOUT`; exception messages never leave the sandbox. `ingest.parse` checks the self-check before every job (not isolated → non-retryable failure), streams the landing object in, uploads the parts to locked Bronze (SSE-KMS, `wheels.raw_lock_days`) and writes a parse report (`bronze/<source>/_reports/batch=<id>.json`): table names, headers and locators stay out of Temporal's history, the workflow gets counts only. Nothing extracted → `NO_TABLES_FOUND`. Deployment-owned: `parse_sandbox_socket`, `parse_timeout_s` | `services/parse_sandbox/`, `parse_worker/{sandbox_client,sandbox_protocol,parsing,storage}.py` | ✅ |
| P1-T10 | Ingestion Manifest v1 JSON Schema + validator + writer. ADR-0017: the schema file is the contract (strict, `additionalProperties: false`); `dcs_contracts` ships a byte-identical copy kept in step by `make codegen` and a test; errors name path and rule, never values; CLI `python -m dcs_contracts.manifest`. `ingest.manifest` builds each file's manifest from the parse report and the upload row and stores it under the same lock (`bronze/<source>/_manifests/batch=<id>.json`, canonical bytes, so retries write nothing). `consent_record_id` stays null until O-04 (P1-T12b) | `contracts/ingestion_manifest.v1.json`, `packages/py/dcs_contracts`, `parse_worker/manifest.py` | ✅ |
| P1-T11a | Tenant migration (dcs_cbm 0002): `raw_registry.ingestion_batch`, `raw_dataset`, `dataset_profile`, `column_profile`, `review_item`. ADR-0018: batches and dataset descriptions are immutable (triggers; no DELETE for the worker role); CBM 0.1 rolled out to existing tenants by `TenantMigrateWorkflow`, canary first (panel: `chassis.tenant_migration_canary_percent`). `registry.register_batch` (control worker, queue `registry`) registers any channel's manifest from the manifest and the Bronze Parquet footers, commits once and announces `ingestion.batch.committed`; the ingest workers never hold tenant DB credentials | `dcs_cbm/migrations/`, `control_api/registry.py`, `workflows/` | ✅ |
| P1-T4a | Delimited parser: encoding (charset-normalizer), dialect sniffing, header detection, ragged rows → quarantine. ADR-0019: decisions from the first MiB / 200 records, one streaming pass; charset-normalizer limited to business code pages, near-ties broken by how broken each reading looks; preamble and over-long rows go to a sibling `quarantined rows` dataset (P12), short rows padded, counts as warnings; golden corpus, Hypothesis round-trip and a labelled header set (≥ 95 %) | `formats/delimited.py`, `tests/corpus/delimited/` | ✅ |
| P1-T4b | Spreadsheet parser: calamine + openpyxl (merged cells, formulas → cached value + formula text), multi-table islands, multi-row headers, hidden sheets. ADR-0020: tables are islands cut by blank rows and columns; titles, notes and lone cells go to a sibling `cells outside tables` dataset; up to three header rows when the row above groups them (merged range or a label written once), flattened `Parent / Child`; merged ranges repeat their value; formula text and Excel error values from the OOXML parts (defusedxml), formulas as their own dataset; hidden sheets read and flagged; 20 M-cell limit (`SHEET_TOO_LARGE`). `.numbers` deferred (P1-Q6) | `formats/spreadsheet.py`, `formats/ooxml.py`, `formats/layout.py`, `tests/corpus/spreadsheet/` | ✅ |
| P1-T11b | data-api: `GET /v1/datasets`, `/{id}`, `/{id}/rows?cursor`, `/{id}/profile` (row count, columns, inferred types). ADR-0021: `registry.profile_batch` on the control worker after `finish(ingested)` (never fails the run); sandboxed in-process DuckDB over local copies of the parts; a type only when every value fits (day-first dates preferred, `ambiguous` flagged; leading-zero numbers stay text); above `wheels.profile_full_scan_rows` the first parts are profiled and marked `sampled`. Rows by `__dcs_row_number` with pyarrow over ranged GETs (footer index, LRU), `bronze_uri` re-checked against the TenantContext; D9 refined: no httpfs | `data_api/routers/datasets.py`, `data_api/bronze.py`, `control_api/profiling.py`, `dcs_common/objects.py` | ✅ |
| P1-T12a | Pages S-05 (tus-js-client upload centre, live parse status), D-01 inventory, D-02 explorer (virtualised grid, locator, basic profile). S-05: tickets from a server action, tus with only the ticket as metadata, progress, resume and cancel, live `ingest.status` steps (5 s polling fallback), every reason code explained, "process anyway" for duplicates; control-api gains `GET /v1/uploads` (newest first, `sources:read`). D-01/D-02 refresh on `ingestion.batch.committed` / `dataset.profiled`. D-02 windows rows and columns (fixed sizes), loads pages through a same-origin route that calls data-api with the session token server-side, jumps to any row, and shows where a selected cell came from (`line=` / `sheet=`) and null vs empty | `apps/web`, `control_api/routers/uploads.py` | ✅ |
| **B — all format families** ||||
| P1-T4c | JSON / NDJSON / XML / YAML: flatten to root array, child tables with `parent_id`, XPath record inference, streaming. ADR-0022: one flattening engine (ijson/yajl2_c, line-by-line NDJSON, PyYAML events, defusedxml iterparse); objects in lists are rows, nested objects flatten to `a.b` columns, nested lists become child tables named by path with `_parent_row` = the parent's `__dcs_row_number`; XML records are element paths that repeat under one parent anywhere in the file (first pass), columns are relative XPaths (`@id`, `a/b`, `text()`); values as written (YAML source text, anchors/merges expanded, last repeated key wins with a warning); row locators are JSONPath/XPath with line numbers where the format has them; rows spill to per-table files under a class-refusing unpickler; bad NDJSON lines → `quarantined rows`; limits give `STRUCTURE_TOO_COMPLEX` / `UNSAFE_XML` (new); golden corpus, Hypothesis fast-path equivalence | `formats/structured.py`, `tests/corpus/structured/` | ✅ |
| P1-T4d | Columnar (parquet/avro/orc/feather/arrow), statistical (sav/sas7bdat/dta/xpt + value labels), SQLite (read-only, every table). ADR-0023: declared column types kept as Bronze metadata (`dcs.source_types`); whole floats as integers everywhere. Columnar: records → `data`, structs → dotted columns, every list level a child table with `_parent_row` (maps → key/value, fixed-size lists one JSON cell), values converted column-wise in C, one projected pass per table, Avro decoded once (fastavro) to a temporary Arrow IPC file; statistical: `data` (codes as stored, ISO dates, `.a`-style special missing), `variables` (label, type, format, measure, label set, missing values) and `value labels` tables via pyreadstat, chunked reads, Windows-1252 fallback; SQLite: `mode=ro&immutable=1`, `trusted_schema=OFF`, read-only authorizer, every ordinary/virtual table in creation order with `rowid=` locators, untrusted computed columns left out, `sqlite_schema` dataset last; golden corpora, Hypothesis numbering check | `formats/columnar.py`, `statistical.py`, `sqlite.py`, `tests/corpus/{columnar,statistical,sqlite}/` | ✅ |
| P1-T8a | Archives (zip/7z/rar/tar/tgz/gz/bz2/zst) with bomb limits and path-traversal protection; every child is scanned (ADR-0015) and re-enters the router. ADR-0024: `ingest.archive` expands one level per sandbox job (op `expand`; zipfile, streaming tarfile, gzip/bz2/xz/zstd with tar-in-one-step, `bsdtar` for 7z/RAR), members written as numbered files (names are labels; `..` → `UNSAFE_ARCHIVE_ENTRY`, links counted, never followed); each member hashed, scanned, sniffed and routed like an upload, inner archives depth-first; once the tree is clean, members parse into the upload's one batch (numbers continue, `archive_member` in report and manifest locator, connector `archive/1`); tree-wide budget metered as read; malware or a crossed limit quarantines the whole upload; encrypted 7z/RAR found by sniffing headers. Panel: `wheels.archive_max_depth`, `wheels.archive_max_entries`, `wheels.archive_max_expanded_gb`, `wheels.archive_max_ratio`; deployment-owned: parse-worker `TMPDIR` (`ingest-work` volume) | `parse_worker/{archives,pipeline,manifest}.py`, `formats/archive.py`, `sniff.py`, `parse_sandbox/{server,job}.py`, `tests/corpus/archive/` | ✅ |
| P1-T8b | Unsupported format → `UNSUPPORTED_FORMAT` quarantine + concierge case stub (visible in M-08 later). `ingest.finish` opens a `concierge_case` (kind `unsupported_format`) in the transaction that writes the final state, so a retry never counts a file twice; unsupported archive members count too (`ArchiveOutcome.unsupported`, format → members), also when the upload is ingested. Grouped per org and sniffed format while open (payload: format, file and upload counts, 50 most recent upload/run IDs; never file names); a resolved or closed case is never reopened; audited `concierge.case_opened`. Customer text says the team has been told | `parse_worker/{concierge,pipeline}.py` | ✅ |
| P1-T6a | MS Access (mdbtools), dBase/FoxPro (dbfread + memo + codepage) | `formats/access.py`, `dbf.py` | ⬜ |
| P1-T6b | Tally XML/JSON exports (vouchers, ledgers, stock items, parties), QuickBooks IIF/QBO | `formats/tally.py`, `quickbooks.py` | ⬜ |
| P1-T6c | OFX/QFX/QIF/MT940/CAMT.053 → transactions table | `formats/bank.py` | ⬜ |
| P1-T7a | `parse-docs` image: Docling + pdfplumber + Tesseract (eng+hin); tables → datasets, text → tenant `documents` store | `services/parse_docs/` | ⬜ |
| P1-T7b | Images: OCR + invoice/receipt template detection → key-value candidate rows (no LLM in P1) | `parse_docs/images.py` | ⬜ |
| P1-T7c | E-mail files (eml/msg/mbox/pst; attachments re-enter), vCard / iCalendar | `formats/email.py`, `contacts.py` | ⬜ |
| P1-T7d | Fixed-width + COBOL copybook compiler, EBCDIC (cp037/cp500), COMP-3 | `formats/copybook.py` | ⬜ |
| P1-T5a | ADR-0013 + `restore-runner` (rootless DinD, no egress) + SQL dumps (pg plain/custom, MySQL) | `services/restore_runner/` | ⬜ |
| P1-T5b | MSSQL `.bak` / `.bacpac` restore (Express, 10 GB cap → concierge above) | `restore_runner/mssql.py` | ⬜ |
| **C — other entry points, pages, panel** ||||
| P1-T9a | E-mail-in: `InboundMail` adapter (SES / dev `mail-in`), per-tenant address + allowlist, attachments → pipeline | `services/mail_in/`, `routers/inbound.py` | ⬜ |
| P1-T9b | `sftp-gateway` (asyncssh): key-only, virtual chroot, stream to staging, start workflow on close | `services/sftp_gateway/` | ⬜ |
| P1-T12b | Pages O-01 business profile, O-04 consent (versioned DPA, LLM mode, retention; the manifest writer then links the active record in `consent_record_id`, ADR-0017), S-01 sources overview, S-08 source detail (file variant), S-09 run detail | `apps/web` | ⬜ |
| P1-T12c | Panel: Wheels settings (§2); M-03 tenant detail shows sources and recent runs | `config/catalog.py`, `apps/admin` | ⬜ |
| **D — corpus, quality, gate** ||||
| P1-T13a | Messy Data Corpus v1 generator (Faker en_IN / en_GB; tenants A–E of §14.5) + golden-snapshot harness | `fixtures/corpus/`, `tests/corpus/` | ⬜ |
| P1-T13b | Binary fixtures to reach ≥ 120 files: `.mdb` (Jackcess in a JVM container), `.bak` (built in an mssql container), `.sav`, `.pst`, EBCDIC + copybook; every file with an `expected/` snapshot | `scripts/corpus/` | ⬜ |
| P1-T14 | Security tests: zip bomb, nested depth, `../` traversal, EICAR, malformed XLSX/PDF never crash the worker; Hypothesis fuzzing of CSV dialects/encodings; header detection ≥ 95 % on the corpus | `tests/security/` | ⬜ |
| P1-T15 | Performance + resilience: 1M-row CSV ingested and previewable < 3 min; 2 GB resumable upload killed mid-way and resumed; duplicate upload dedupe | `tests/perf/` | ⬜ |
| P1-T16 | E2E (ZIP with xlsx + csv + pdf → D-01 / D-02 locators), demo script, ADRs, PROGRESS, gate report | `tests/e2e/`, `docs/` | ⬜ |

## 4. Tests required (from §13 Phase 1)
- Unit/property: every parser against corpus snapshots (golden tests); Hypothesis fuzzing of CSV dialects and encodings;
  header detection accuracy ≥ 95 % on the corpus
- Security: zip bomb, nested archive depth, path traversal, EICAR, malformed XLSX and PDF quarantined, never a crash
- Integration: 2 GB resumable upload with kill/resume; e-mail-in with attachment; SFTP drop
- Idempotency: same file twice → deduplicated by checksum (force re-ingest possible)
- Isolation: every new control-api and data-api route classified and attacked with tenant B's IDs
- E2E: ZIP with xlsx + csv + pdf → all datasets in D-01 with correct locators in D-02

## 5. Acceptance criteria
- [ ] 100 % of corpus files parse to the expected snapshot or are quarantined with the correct reason code
- [ ] Every Bronze row traces back to the file and to its sheet/row or page/table (`__dcs_source_locator`)
- [ ] Landing objects are immutable (Object Lock in staging/prod; dev equivalent per D10)
- [ ] A 1M-row CSV is ingested and previewable in under 3 minutes on the dev stack
- [ ] Parsers run without network and as non-root (verified by test)
- [ ] Every operator-owned value introduced is a panel setting or listed as deployment-owned (ADR-0011)

**Demo:** upload `northwind_members.xlsx` (merged headers, two tables in one sheet), `tally_daybook.xml`,
`old_billing.mdb`, `scan_invoice.jpg` → show datasets, profiles and locators.

## 6. Risks and questions for the founder
1. **MSSQL edition (D5):** Express (10 GB cap) instead of Developer, for licence safety. Larger backups → concierge.
   **Founder: use Express (2026-12-03).**
2. **E-mail-in domain:** the spec uses `in.dcs-pis.app`. A real domain with MX records is needed before staging; until
   then dev uses a local domain. Which domain will DCS own?
   **Founder: use a local domain for now (2026-12-03).** Default `in.dcs.local`, a Wheels panel setting, so the real
   domain is entered in the panel once DCS owns one (with MX records) before staging.
3. **Corpus samples:** some binary formats (`.pst`, `.mdb`) are hard to generate on Linux. Plan: generate where
   possible (JVM/mssql containers); any public sample file is used only if its licence allows redistribution.
4. **Size:** the spec estimates 3 weeks for 3–4 engineers. I will build milestone by milestone (A → D), committing
   after each task with tests, and report at the end of each milestone.
5. **Local machine:** Docker Desktop has an 8 GB VM; the new images (docs/OCR, restore runner, mssql) are heavy. The
   heavy services get a compose profile (`--profile heavy`) so `make dev` stays under the 5-minute boot target.

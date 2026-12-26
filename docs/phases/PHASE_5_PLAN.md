# Phase 5 Plan — Floor 1c: Databases, Bridge Agent, Legacy

Spec references: §0, §2, §4.1, §5.1, §5.2 (router step 3), §5.5, §5.6, §5.7 (entry point 5, Bridge folder watch),
§5.9, §5.11, §5.12, §6.4 (templates before the model), §8.5, §8.8, §9 (S-04, S-07, M-06; S-01, S-08, S-09, O-03, S-02
and H-01 updated), §10.1 (`/v1/bridge/...`, database sources), §11.1 (`bridge_agent`, `source`, `credential`,
`sync_state`, `sync_run`), §13 Phase 5, §14.1, §14.2, §14.4, §14.5, §16 R5, §17.1, §17.7, ADR-0010.
Founder rules in force: ADR-0011 (operator-owned values are panel settings), MFA always on, ADR-0012 regions, ADR-0010
(Bridge in Go, outbound-only mTLS), plan D4 of Phase 2 (no LLM on the data path), P4-Q7 (control-api never holds a
secret it could open), P4-Q11 (an entry with an engine goes to the database channel wherever it runs) and P4-Q12
(`search_performance_daily` with this phase's CBM additions).

**Objective:** DCS reaches a client's databases and the legacy software on its premises without the client opening
any inbound port. An owner connects a database (directly, through an SSH tunnel, or through the Bridge) with a
read-only user, picks tables, and gets a snapshot and then increments. An owner installs the Bridge Agent on a Windows
PC in under 5 minutes, pairs it, sees the Tally companies, and three financial years of ledgers and vouchers land in
core and update the toolkit.

**Out of scope:** CDC (Debezium, logical replication: P9+, §5.6), the `qbxml` adapter for QuickBooks Desktop (P9+,
§5.9), DB2 through a JVM sidecar (P9+; IBM i is reached through the Bridge's `odbc` adapter), mainframe extracts (the
file channel already reads copybooks), applying hard deletes to core (P7, as P4-Q5), the assisted browser (P6), plans
and billing (P8), and a public apt/yum repository and the production signing ceremony (P9).

**Status: approved by the founder (BHASKAR2411) on 2026-12-24:** "phase 5 go", then, after asking whether an app
has to be installed (only by businesses whose data lives in software on their own PC; everyone else uses the website
alone), "ok app is approved along with phase 5 plan", with the proposals for questions 1 to 9 (recorded as P5-Q1 to
P5-Q9 in `docs/OPEN_QUESTIONS.md`). Downloads, installs on the founder's PC, billed AWS time and accepting a
licence are still asked for when their task comes.

## 1. Architecture decisions (approve or change)

| # | Decision | Why | Alternative |
|---|---|---|---|
| D1 | **Two contract changes.** **Connector Spec v2** (`contracts/connector_spec.v2.json`, ADR): v1 plus a `database` block (engine, default port, TLS modes, which network paths it supports, discovery and extraction capabilities, the read-only user snippet's template) and a `generated_key_pair` auth (DCS makes the key pair and shows the public half: SSH, Snowflake). The 28 API connectors stay on v1; `dcs_contracts.connector_spec` reads both by version, as Mapping Spec does. **Bridge Protocol v1** (`contracts/bridge/v1/bridge.proto`, ADR): pairing, the agent's stream, every job type as a typed message with validation rules (protovalidate), chunks, heartbeats and updates; Go and Python code generated with `buf`. **Ingestion Manifest v1 is unchanged**: its `channel` already has `DATABASE` and `BRIDGE`. | §0.1.3; three programs in two languages must agree on one definition. | JSON Schema for the Bridge too (no streaming, no generated Go types) |
| D2 | **Database connectors on the Connector SDK** (`dcs_connector_sdk.sql`, one package per engine in `connectors/`). SQLAlchemy Core for reflection, identifier quoting and dialects, over §5.6's drivers (psycopg 3, PyMySQL, pyodbc + msodbcsql18, python-oracledb thin, pymongo). **DCS writes every statement, and only `SELECT`**, from identifiers it reflected; nothing the owner types becomes SQL. A session starts with a read-only transaction, a statement timeout and a lock timeout, set per engine. **Snapshot:** keyset pages ordered by the primary key (or a unique index), resumable; a table larger than the per-sync row guard is read over several syncs, from where the last one stopped. **Increment:** a cursor column the owner confirms, from a heuristic (`updated_at`-like timestamps, MySQL `ON UPDATE`, SQL Server `rowversion`), read from the cursor inclusive with P4's hashed boundary keys. A table with no key and no cursor is re-read whole while under the guard; above it the owner picks a column. Sampling is for previews and profiles only, never for loads. Values land as typed JSON in landing (`.jsonl.zst`), then Bronze by the existing writer. A whole re-read every 7 days (panel) reads rows a cursor missed, and deletions are found against it (P4-Q5: recorded in Bronze, applied in P7). MongoDB pages by `_id`, its schema from a sample, nested documents flattened by ADR-0022. | §5.6; one SDK, one landing and Bronze path. | dlt's `sql_database` source (it keeps its own state, P4 D2) |
| D3 | **Warehouses over their REST APIs**, on the SDK's REST client and cassettes, like P4. **BigQuery:** snapshots by `tabledata.list` (no query cost to the client); increments by a query capped by `maximumBytesBilled` (panel), so DCS never runs up the client's bill. Sign-in through P4's `google` provider (`bigquery.readonly`) first; a service-account key for organisations that allow keys (Google blocks key creation by default for organisations created since May 2024). **Snowflake:** SQL API v2 with key-pair sign-in: DCS makes the key pair, the owner runs `ALTER USER ... SET RSA_PUBLIC_KEY` (Snowflake is ending password-only sign-ins in 2026); the owner names a warehouse, whose credits are the client's, said so on S-04. | Small images, the same replay testing as P4, and no surprise costs for the client. | The vendors' Python SDKs (heavy, and Snowflake's protocol cannot be replayed from cassettes) |
| D4 | **Network paths** (§5.6). (1) **Direct**: the host goes through the egress guard, extended to databases: resolved once, refused when private, link-local, the metadata address or DCS's own ranges, then the driver connects to the checked address while TLS verifies the name (each driver's way, tested per engine). TLS is required and verified; a private CA can be uploaded, or the server's certificate pinned once the owner confirms its fingerprint. **Plaintext is refused over the internet**; it is allowed only inside an SSH tunnel. The **static egress addresses** to allowlist are a panel setting per region, shown on S-04. (2) **SSH tunnel** (paramiko): the acquire worker makes an Ed25519 key pair per source and seals the private half (it never leaves the worker, P4-Q7); S-04 shows an `authorized_keys` line that allows forwarding to the database's address only (`restrict,port-forwarding,permitopen=...`). The bastion's host key is pinned at the first test, after the owner confirms its fingerprint; a changed key stops syncs, with a reason and a notification. The bastion goes through the guard; the database behind it may be private. (3) **Bridge** (D5 to D8): the preferred path for a database on the premises. | §5.6, §8.8 SSRF; least privilege; no key ever leaves DCS's worker or the owner's machine. | The owner uploads a private key; TLS optional |
| D5 | **Bridge Relay** (`services/bridge_relay`, Go): stateless replicas behind a layer-4 load balancer on 443 (TLS passes through to the relay). TLS 1.3; a client certificate is optional at the handshake and required by every call but `Pair`. An agent is its certificate: organisation and agent ID in a URI SAN, checked against `bridge_agent` (active, fingerprint) on connect and before every job; **a revoked agent's stream closes at once** (Postgres `LISTEN/NOTIFY`). The agent CA's key is a KMS asymmetric key in production (`crypto.Signer`, never exportable) and a file in dev, as `KeyService` does. Certificates last 30 days (panel) and renew over the stream. **Jobs** are rows in `bridge_job`: the acquire worker writes them; the replica holding the agent's stream leases them (`SKIP LOCKED`), sends the typed job, and takes the agent's chunks back over the same stream. It writes each chunk to the tenant's staging prefix, the key made from the certificate's organisation and the job, never from the message, checked by hash, idempotent by chunk index. The relay parses nothing and opens nothing: its Control DB login `dcs_control_bridge` reads and writes the Bridge tables only, and it may write only to Bridge staging. gRPC over HTTP/2, a WebSocket carrying the same frames as the fallback, CONNECT proxies honoured. | §5.9, §4.1; a relay that holds no state and no secret. | The relay runs Temporal activities (a job would land on a replica that does not hold the agent's stream) |
| D6 | **Bridge Agent** (`bridge_agent/`, Go, ADR-0010): one static binary per platform (Windows x64, Linux x64 and arm64; cgo only for Linux ODBC), and a 32-bit Windows helper for 32-bit ODBC drivers (Jet, Visual FoxPro, old Access), which a 64-bit process cannot load. It runs as a Windows service under a virtual service account, or a systemd unit as its own user. **Pairing:** the code (8 characters, 15 minutes, single use, stored hashed, tried a few times per hour at most) comes from the MSI's `PAIRING_CODE` property or the local page. The P-256 key is made on the machine and kept there (DPAPI on Windows, a 0600 file on Linux). **The machine decides what can be read; the web decides what is read and when:** adapters, ODBC DSNs, folders and local database credentials are set on the agent's local page (127.0.0.1 only, a per-install token, the Host header checked) and kept on the machine. They are never sent to DCS, so the relay needs no decrypt permission (§5.5 gives it one; it is left unused). S-07 chooses among what the agent offers. **Typed jobs only:** no SQL text, command or path outside the allowlist crosses the wire; the agent builds each `SELECT` from identifiers it discovered. **Spool:** pure-Go SQLite, each chunk sealed with AES-256-GCM (its key held by DPAPI or a 0600 file), capped, resumed after a reconnect, deleted once acknowledged. **Throttle:** a CPU cap (a Windows job object, systemd's `CPUQuota`, default 20%), low I/O priority, and heavy jobs held outside business hours unless the owner says run now. Logs are JSON, rotated, redacted with `dcs_common`'s rules and shown on the local page. Uninstalling wipes the keys, the spool and the logs. | §5.9; a compromised DCS still cannot read what the owner did not allow, or a password it never held. | Credentials kept in DCS's vault and sent with each job |
| D7 | **Signed updates and staged rollout.** A release manifest (version, each platform's SHA-256 and size, the lowest version it may replace) signed with an ECDSA P-256 key (KMS in production, a file in dev). The agent carries two public keys (current and next, for rotation) and refuses a bad signature, a wrong hash or a downgrade. Binaries are Authenticode-signed too. M-06 sets each release's rollout percentage over a stable hash of agent IDs, can pause or roll back, audited. An agent updates in its maintenance window, keeps the previous binary, and restores it if the new one has not reconnected within 15 minutes (panel). | §5.9, threat model line 997. | Updates only by reinstalling |
| D8 | **Installers.** MSI built with WiX on CI's Windows runner (installs the service, takes `PAIRING_CODE` for silent installs, removes keys on uninstall) and Authenticode-signed; deb and rpm built with nfpm and signed with GPG. Until the production code-signing certificate exists (question 1), CI signs with a test certificate and the Windows job checks the signature against it. Downloads come from the object store (a CDN in production), and S-07 shows each file's SHA-256. One installer for everyone: the pairing code, not the file, says whose it is. | §5.9, §13 P5-T6; MSI is what IT departments deploy by policy. | An EXE installer (Inno Setup, NSIS) |
| D9 | **Tally through the reports an owner would export.** The `tally` adapter asks TallyPrime's (or Tally.ERP 9's) XML server for List of Companies, the masters (ledgers, groups, stock items, units, cost centres, godowns, voucher types) and the Day Book per company per month. Phase 1's parser (ADR-0026, which already reads HTTP exports) and the Tally templates therefore apply unchanged. **Increments:** each company's last alteration IDs say whether anything changed; if so, the agent re-exports a rolling window (panel, 60 days). A weekly re-export of the current and previous financial years catches back-dated edits; vouchers update in place by Tally's GUID. One request at a time (Tally is single-threaded and freezes while it exports), timeouts, control characters and encodings cleaned, and nothing heavy in business hours. Only loaded companies can be exported; the setup guide says how to load them at start. A **Tally simulator** (Go) serves the corpus' exports, filtered by company and dates, to tests, CI and the dev stack. | §5.9's adapter table; one parser for exported and bridged Tally. | Inline TDL collections (a second response format to parse) |
| D10 | **Other adapters.** `sql`: local SQL Server, MySQL, Postgres and Oracle through pure-Go drivers (go-mssqldb, go-sql-driver/mysql, pgx, go-ora), with D2's read plans; **one fixture of read plans and expected SQL per dialect, in the contract, checked by both the Python and the Go tests** so the two never drift. `odbc`: Windows' `odbc32.dll` called directly (no cgo), the 32-bit helper when a DSN needs it, unixODBC on Linux; tables found by `SQLTables`/`SQLColumns`. `files`: watched folders and SMB shares, a file sent once its size and time hold still, deduplicated by checksum, capped in size; each becomes an upload (channel `bridge`) for the file pipeline, as P4's drives do. `report_spool`: folders where legacy software prints reports (PDF, TXT, PRN), sent to the document and fixed-width parsers. A FoxPro or Access application whose driver is missing is read by `files` (the file pipeline already parses `.dbf` and `.mdb`). | §5.9, §5.7 entry point 5. | SQL generated in Python and sent to the agent (arbitrary SQL on the wire) |
| D11 | **Mapping, CBM and routing.** A database table or a bridged table maps through the existing step: parser family named after the engine (`postgres` ... `odbc`), so a template can bind to a known schema (ADR-0067), and later batches carry their mapping (ADR-0120). Tally gets templates for its masters (ledgers into `ledger_account`, and into `party` under Sundry Debtors and Creditors; stock items into `product` and `inventory_item`; godowns into `location`). **CBM minor version** (ADR, migration): `search_performance_daily` (P4-Q12) and a `cost_centre` dimension (question 6), then Search Console's and Tally's cost-centre templates. **Router** (P4-Q11): an entry with an engine goes to DATABASE wherever it runs; on the premises, BRIDGE first (`sql`), with DATABASE through a tunnel as the other option; `adapter` entries go to BRIDGE. `BUILT` gains DATABASE and BRIDGE. | §5.2, §6.4, R7. | Database tables always to review |
| D12 | **Schedules and freshness:** P4's `SourceSchedulesWorkflow`; databases every 6 hours by default and the Bridge nightly in a window (01:00 to 05:00 in the organisation's time zone), both panel settings (§5.11). A job waits for an offline agent up to 12 hours (panel), then fails `agent_offline`; an agent unseen for 3 minutes is offline, and offline for a day notifies the `sources:write` roles once per episode, as P4's stale sources do. | §5.11. | Cron on the agent |
| D13 | **Test rigs.** Testcontainers per engine (Postgres, MySQL, MariaDB, SQL Server, Oracle Free, MongoDB) with seeded schemas of awkward types (arrays, JSON, intervals, zero dates, unsigned 64-bit, `sql_variant`, `NUMBER` without scale, `Decimal128`, LOBs) and a 10-million-row table. **SQL Server has no ARM64 image**, so its container tests run in CI's x86 job, and the build server skips them (said so in the gate). Warehouses by synthetic cassettes from the API references, then recordings and a nightly live job (question 5). Go: race tests, golangci-lint, govulncheck and a licence check in `make lint` and CI; relay and agent together in compose with Postgres and MinIO (Linux CI); a Windows runner job for the MSI's install, service and uninstall. | §13's tests; §14.2 (no live calls in CI). | Fakes for every engine |

New ADRs (numbers from 0152): Connector Spec v2 and the database layer; warehouses; network paths, egress and SSH;
Bridge Protocol v1; the relay; the agent; updates and rollout; installers and signing; the Tally adapter; the other
adapters; database and Bridge mapping and the CBM minor version; router, schedules and the pages.
New contracts: `connector_spec.v2.json`, `contracts/bridge/v1/bridge.proto`.

## 2. Control-panel settings this phase adds (ADR-0011)

Wheels, databases:
- Default sync interval (6 hours); statement timeout (300 s); lock timeout (10 s); rows per page (50,000); most rows
  read per table per sync (10 million); preview sample (1,000 rows); connections per source (2); the whole re-read
  (every 7 days, ADR-0152 §6); a date-time cursor's lookback (5 minutes); the largest value kept (1 MiB).
- BigQuery's bytes-billed cap per query (10 GiB); SSH connect timeout (20 s).
- Static egress addresses per region (a list; empty means S-04 offers SSH and the Bridge only).

Wheels, Bridge (M-06):
- Pairing: code life (15 minutes), tries per hour per address (10). Certificate life (30 days).
- Agents: offline after (3 minutes), notify after offline (24 hours), job wait for an offline agent (12 hours).
- Work: nightly window (01:00 to 05:00), business hours (Monday to Saturday, 09:00 to 19:00), CPU cap (20%), spool cap
  (2 GiB), largest file sent (5 GiB).
- Tally: export chunk (1 month), re-export window (60 days), weekly full re-export (day).
- Updates: maintenance window, rollback after (15 minutes). Each release's rollout percentage is staff data in M-06,
  audited, not a setting.

Deployment-owned (listed read-only): the relay's public address and server certificate, the agent CA's key (KMS), the
update signing key (KMS) and the public halves built into the agent, the Authenticode certificate (release pipeline,
hardware-held) and the packages' GPG key, and the NAT gateways whose addresses the panel lists.

## 3. Tasks (each ≤ 1 day)

As before, milestone A is a thin vertical slice and B to D widen it. One commit per task after the gate; a report at
each milestone end. Tasks may split while building, never merge silently.

| ID | Task | Main files | Status |
|---|---|---|---|
| **A — vertical slice: a Postgres database reaches core and the toolkit updates** |||||
| P5-T1a | `dcs_connector_sdk.sql`: Connector Spec v2, discovery (schemas, tables, views, columns, keys, foreign keys, row estimates, cursor heuristic), keyset and cursor read plans, the session guards, typed values into landing and Bronze | `packages/py/dcs_connector_sdk/`, `contracts/connector_spec.v2.json` | |
| P5-T1b | `connectors/postgres`: a container with the awkward-types schema; DDL and writes impossible (guard tests); the database contract suite, generated from the spec | `connectors/postgres/`, `dcs_connector_sdk/sql/contract_test.py` | |
| P5-T2a | Database sources: `POST /v1/sources` channel `database`, settings checked against the spec, P4's write path for passwords, check, discover (tables), sync; the read-only user snippet; the acquire worker's database path behind the extended egress guard (D4); isolation tests | `control_api/connectors.py`, `acquire_worker/` | |
| P5-T7a | Database tables into core: parser family per engine, carried mappings for later batches; an integration test from the container to core and a changed assessment | `mapping_worker/`, `dcs_cbm/templates/` | |
| P5-T8a | S-04 for Postgres (engine picker showing what is built, host, port, database, TLS, snippet, test, table picker); S-08's Tables tab and S-09 for database sources | `apps/web/app/(app)/sources/new/database/`, `sources/[sourceId]/` | |
| **B — vertical slice: Tally on a PC reaches core through the Bridge** |||||
| P5-T3a | Bridge Protocol v1 (`.proto`, validation rules, `buf` codegen for Go and Python); the Go workspace; Go's lint, tests, vulnerability and licence checks in `make`, CI and `gate.sh` | `contracts/bridge/v1/`, `go.work`, `Makefile`, `.github/workflows/ci.yml` | |
| P5-T3b | Control migration (`bridge_agent`, `bridge_pairing`; while building: `bridge_job` and `bridge_chunk` moved to P5-T3d and `bridge_release` to P5-T4c, beside the code that uses them), login `dcs_control_bridge`; `POST /v1/bridge/pairing-codes`, `GET /v1/bridge/agents`, `DELETE /v1/bridge/agents/{id}`, audited; isolation tests | `control_api/bridge.py`, Control migrations | |
| P5-T3c | bridge-relay: TLS and mTLS, `Pair` (code, CSR, certificate from the CA signer), the agent's stream, registry and heartbeats, renewal, revocation that closes streams | `services/bridge_relay/` | |
| P5-T3d | Jobs and chunks: leases, typed jobs, staging writes, idempotence, the WebSocket fallback; the acquire worker's Bridge path in `SyncSourceWorkflow` (dispatch, wait with heartbeats, chunks into landing and Bronze or into uploads). While building: split into d1, the relay's half, and d2, the acquire worker's | `services/bridge_relay/`, `acquire_worker/bridge.py` | |
| P5-T4a | bridge-agent core: configuration, pairing, key storage (DPAPI, 0600), mTLS client, the stream with backoff, proxies, the typed dispatcher, redacted logs | `bridge_agent/` | |
| P5-T4b | Agent spool and resume, throttling and business hours, the Windows service and systemd unit, the local page (pairing, status, logs, allowlist, pause) | `bridge_agent/` | |
| P5-T5a | `tally` adapter (companies, masters, Day Book by month, alteration-ID gate, re-export windows) and the Tally simulator | `bridge_agent/adapters/tally/`, `bridge_agent/tallysim/` | |
| P5-T7b | Tally into core: masters templates, several companies, three financial years; an integration test from the simulator through agent, relay and file pipeline to core. While building: what the reader asks for and when (`acquire_worker/tally.py`) is here, not in P5-T5a | `dcs_cbm/templates/tally.py`, `acquire_worker/tally.py`, `tests/bridge/` | |
| P5-T8b | S-07: pairing code, agents (online, version, host, adapters), revoke; the Tally companies an agent sees become sources, one each, read at night (ADR-0164); S-01, S-08 and S-09 for them. The installers with their SHA-256 come onto the page with the files themselves (P5-T4c, P5-T6) | `apps/web/app/(app)/sources/bridge/`, `apps/web/lib/bridge.ts`, `services/control_api/src/control_api/bridge_sources.py` | |
| **C — breadth: engines, tunnels, adapters, installers, updates, pages** |||||
| P5-T1c | `mysql` and `mariadb` (zero dates, unsigned, `ON UPDATE` cursors) | `connectors/` | |
| P5-T1d | `mssql` (`rowversion` cursors; CI's x86 job) and `oracle` (thin mode) | `connectors/` | Split: d1, `oracle` (ADR-0185); d2, `mssql` (ADR-0186): Microsoft's driver, through a gate of ours that connects and makes TLS |
| P5-T1e | `mongodb` (`_id` keyset, schema from a sample, nested documents) | `connectors/mongodb/` | |
| P5-T1f | `bigquery` and `snowflake` (D3): cassettes, the bytes-billed cap, the generated key pair | `connectors/` | |
| P5-T1g | Found in P5-T5b4: DCS's own connectors take a page of 1,000 rows into memory whatever they weigh. Pages end at a size in bytes, as the agent's do. **Done** (ADR-0190) | `dcs_connector_sdk/sql/` | |
| P5-T2b | SSH tunnels (D4): generated keys, the restricted `authorized_keys` line, host-key pinning, the guard on bastions. asyncssh, already in the product, instead of paramiko, and in the worker instead of the SDK (ADR-0175 §1) | `acquire_worker/tunnel.py`, `control_api/ssh.py` | |
| P5-T2c | Static egress addresses (panel, S-04); TLS choices (verified, an uploaded CA, a pinned certificate); plaintext refused outside a tunnel. While building: a credential is held to the host it was typed for (ADR-0166 §4) | `control_api/certificates.py`, `control_api/config/catalog.py`, `acquire_worker/egress.py` | |
| P5-T5b | `sql` adapter with the shared read-plan fixtures, checked by Python and Go | `bridge_agent/internal/database/`, `contracts/examples/bridge/read_plans.json`, `acquire_worker/`, `control_api/`, `apps/web/` | Split: b1, the agent reads PostgreSQL, and the statements of all four engines are held to the connectors' (ADR-0177); b2, DCS's side: such a database as a source, its tables, syncs and pages (ADR-0178); b3, MySQL and MariaDB (ADR-0184); after P5-T1d, as each is held to DCS's own connector: b4, Oracle (ADR-0187), and b5, SQL Server (ADR-0188) |
| P5-T5c | `odbc` adapter (Windows without cgo, the 32-bit helper, unixODBC); the corpus' Access database read on the Windows runner | `bridge_agent/internal/odbc/`, `bridge_agent/internal/database/odbc.go`, `bridge_agent/internal/update/helper.go` | Split: c1, the agent reads Access files and data sources on Windows, each driver in a process of its own (ADR-0179); c2, DCS's side: such a file or data source as a source, and dates kept with a time (ADR-0180); c3, data sources on Linux: unixODBC in a small cgo program the agent carries (ADR-0189) |
| P5-T5d | `files` and `report_spool` adapters into the file pipeline (upload channel `bridge`) | `bridge_agent/internal/folder/`, `acquire_worker/folders.py`, `control_api/bridge_sources.py`, `parse_worker/` | One adapter for both folders; the machine keeps what it sent, DCS says what it kept (ADR-0168). Two commits: the folder, then the parser of printed reports (ADR-0168 §7: by rules alone; what is no row is kept beside the rows with its reason) |
| P5-T4c | Signed updates and staged rollout (D7): manifests, the relay's offer, the agent's checks, swap and rollback; while building: `bridge_release` and its staff API (ADR-0169). M-06's page is P5-T8d's; the downloads' address and the builds that carry the version and the keys are P5-T6a's | `bridge_agent/internal/update/`, `services/bridge_relay/`, `control_api/bridge_releases.py`, `scripts/bridge_release.py` | |
| P5-T6a | Installers (D8): MSI with WiX, deb and rpm with nfpm, signing with the test certificate, downloads served | `bridge_agent/packaging/` | Split: a1, DCS's side: a release names its installers, S-07 offers them (ADR-0181); a2, the agent's side: its folders made before it runs, everything it keeps deleted when it is removed (ADR-0182); a3, the packages (ADR-0183) |
| P5-T6b | CI's Windows job: install, service running, pair with a relay started in the job, the Tally simulator, a job, uninstall wiping keys; no listening port but 127.0.0.1 | `.github/workflows/ci.yml` | One test for Windows and Linux, `bridge_agent/internal/installed` (ADR-0183 §7) |
| P5-T8c | S-04 for every engine: TLS options, SSH tunnel, snippets, the warehouses' sign-ins, egress addresses | `apps/web/app/(app)/sources/new/database/`, `apps/web/components/sources/database-*.tsx` | S-08's settings of a database share the form; DCS waits where the owner has something to do first (ADR-0176) |
| P5-T8d | M-06: agents by tenant, version, online state, releases and rollout, revoke | `apps/admin/app/(console)/bridge/`, `control_api/bridge_fleet.py` | A computer is an ID to staff, never its owner's name for it (ADR-0170) |
| P5-T9 | Router and onboarding (D11): DATABASE and BRIDGE built, P4-Q11's rule; O-03's Connect for them; S-02's offers; H-01's tile for agents offline | `control_api/acquisition.py`, `apps/web/lib/plan.ts` | Built is asked per tool, from the connectors and adapters this release has, whenever the plan is read (ADR-0167) |
| P5-T7c | CBM minor version: `search_performance_daily` and `cost_centre` with their migration; Search Console's template; Tally's cost centres, and its payroll's people kept apart from them (ADR-0165) | `dcs_cbm/entities/`, `dcs_cbm/templates/` | |
| **D — contract suites, security, performance, gate** |||||
| P5-T10 | The database contract suite over every engine; the Go conformance of read plans; a nightly live job for the warehouses whose accounts exist | `dcs_connector_sdk/live.py`, `tests/connector_contract/`, `.github/workflows/` | The suite and the plans' conformance came with each engine (ADR-0153, ADR-0177). Left for here: the live job reads the two warehouses (ADR-0149), and a test that every engine the agent offers is held to its connector |
| P5-T11 | Security: relay tenant isolation, no untyped job (fuzzed), revoked certificates refused, a badly signed update refused, pairing brute force, SSRF through database hosts and bastions, no secret in a response or a log (the agent's too), isolation of every new route | `tests/isolation/`, `tests/bridge/`, `bridge_agent/internal/{database,work}/job_fuzz_test.go` | Most came with each task; ADR-0191 says which test holds what. Left for here: jobs fuzzed (whatever DCS sends, a statement says what the same job in plain letters says), whatever a computer sends back, and a search of every program's log in every Bridge test |
| P5-T12 | Performance and chaos: the 10-million-row table keeps to its page size and statement timeout in bounded memory; an agent cut off mid-job spools and resumes with no duplicate; a relay replica killed mid-job; throughput | `connectors/postgres/tests/test_large_table.py`, `tests/bridge/test_chaos.py` | The real programs over a line that is slow, breaks and leads to another relay; also the computer switched off mid-job. The large table is read at its beginning, near its end and by its changes, with the owner's server watched; all of it by hand (`DCS_TEST_WHOLE_TABLE=1`). It showed the table held for the whole read: every reader now has a transaction a page (ADR-0192) |
| P5-T13 | E2E journey, demo script, ADRs, PROGRESS, gate report (with the manual TallyPrime and Windows checks) | `tests/e2e/specs/phase5.spec.ts`, `tests/e2e/office/`, `docs/` | The office is beside the stack (`make office`): a computer with DCS Bridge and the Tally simulator, and a shop's database behind an SSH server |
| P5-T14 | Detail tables linked to their parents (P5-Q10, approved 2026-12-26): Mapping Spec v3 with a reference by another stream's key, written by the rules from declared foreign keys only | `contracts/mapping_spec.v3.json`, `dcs_transform/`, `mapping_worker/` | Added after milestone C's report. Guessed links stay Phase 7's |

35 tasks: A 5, B 9, C 16, D 5.

## 4. Tests required (from §13 Phase 5)
- Testcontainers per engine with seeded schemas (awkward types; a 10-million-row table read in pages and sampled for
  previews); guard tests that DDL and writes are impossible from a DCS session, and that the statement builder emits
  `SELECT` only (a property test)
- The database contract suite from each spec: `check` fails cleanly on bad credentials, discovery is stable, keyset
  reads reach the end, the cursor never goes backwards, increments read only changed rows, the guards hold
- Bridge: agent and relay together in CI (Linux); the Windows runner job for the MSI's install, uninstall and service
  lifecycle
- The Tally simulator replaying the corpus' exports (and real TallyPrime recordings, question 3); a manual check
  against TallyPrime in educational mode, written up in the gate
- Security: no untyped jobs, revoked certificates refused, a badly signed update refused, relay tenant isolation
- Chaos: an agent offline mid-job spools, then resumes
- Isolation: every new control-api and data-api route classified and attacked with another tenant's IDs
- E2E: onboarding lists Tally and a Postgres database, O-03 shows BRIDGE and DATABASE, the agent pairs, both sync,
  the data reaches core and the toolkit updates

## 5. Acceptance criteria
- [ ] An owner installs the agent on Windows 10 or 11 or Server 2016 or later in under 5 minutes, pairs it and sees
  the Tally companies
- [ ] Tally ledgers and vouchers for three financial years land in core
- [ ] Zero inbound ports: a network test shows the agent listening on nothing but 127.0.0.1
- [ ] A database connector on a 10-million-row table keeps to its page size and statement timeout
- [ ] Every operator-owned value introduced is a panel setting or listed as deployment-owned (ADR-0011)

**Demo:** Arjun Traders (the corpus' trader) lists Tally Prime, its old billing system in MS Access, and the Postgres
database behind its web shop. O-03 shows BRIDGE for the first two and DATABASE for the third. The owner downloads the
agent from S-07, pairs it with the code, sees two Tally companies and syncs them; three years of vouchers and ledgers
reach D-07 and T-01's toolkit changes. The Postgres database connects through an SSH tunnel with a read-only user.
Revoking the agent in S-07 closes its connection at once, and its next job is refused.

## 6. Risks and questions for the founder
1. **Code-signing certificate.** Windows warns about unsigned installers (SmartScreen). Since 2023 the CAs issue
   code-signing keys only on hardware or a cloud signing service, in the company's name, for a yearly fee (an OV
   certificate is enough; EV no longer brings SmartScreen reputation by itself). Proposal: build and test with a test
   certificate now; you buy the certificate before the first customer installs (P9 at the latest). The packages' GPG
   key costs nothing and is made with the deployment.
2. **Licence terms to accept.** WiX v7 needs its EULA accepted at build time, and its Open Source Maintenance Fee
   applies once DCS earns US$10,000 a year or more (paid to FireGiant or through GitHub Sponsors). Microsoft's ODBC
   Driver 18 for SQL Server, which §5.6 names, needs Microsoft's licence accepted in the acquire worker's image; Oracle
   Database Free, used only in tests, has Oracle's free-use terms. Proposal: accept all three in your name (WiX is the
   standard for MSIs that IT departments deploy; the driver is Microsoft's supported one). Alternatives: msitools'
   `wixl` (LGPL, a subset of WiX) and the pure-Python `python-tds` driver.
3. **Real Tally recordings.** The corpus' Tally exports are synthetic (Phase 1), and §13 asks for a simulator replaying
   real TallyPrime exports plus a manual check. TallyPrime runs free in educational mode (vouchers only on the 1st,
   2nd and last day of a month), on Windows. Proposal: with your permission I download TallyPrime from Tally's site and
   install it on your PC (or a Windows machine you choose), make a demo company, record exports through the agent, and
   run the manual check; the recordings join the synthetic files. Alternative: you run a 10-minute script I give you.
4. **Windows versions for acceptance.** GitHub's runners are Windows Server 2022 and 2025. Go's current releases run on
   Windows 10 and Server 2016 and later, which matches R5. Proposal: CI covers the MSI on Server 2022 and 2025;
   Windows 11 is checked on your PC with your permission; Windows 10 and Server 2016 on a short-lived EC2 instance on
   the AWS credits (about an hour; I would ask before starting it). Older Windows stays best effort, with files as the
   fallback (R5).
5. **Warehouse accounts.** As P4-Q1: BigQuery (its free sandbox) and Snowflake (a 30-day trial) are built from
   synthetic cassettes; for each account you open, I record cassettes and switch on the nightly live job.
6. **Tally's cost centres.** The CBM has no place for them, and SMEs use them for branch and project accounts.
   Proposal: a `cost_centre` dimension (Domain FIN: code, name, parent, category) in the same CBM minor version as
   P4-Q12's `search_performance_daily`, and journal lines' allocations to it kept in their attributes until P7.
   Alternative: keep them in Bronze until a later CBM version.
7. **Local credentials stay on the machine (D6).** §5.5 lets the relay decrypt source secrets. I propose it never
   needs to: passwords for local databases and DSNs are typed on the agent's local page and never reach DCS.
   The cost: a password changes on the machine, not in the web app. Approve?
8. **Plaintext database connections (D4).** Refused over the internet; allowed inside an SSH tunnel or through the
   Bridge. Some small hosts serve MySQL without TLS, so those owners need the tunnel or the Bridge. Approve?
9. **Size.** The SPEC estimates three weeks. The Go relay, agent and installers are new ground for this repo (Go on
   the build server, a Windows job in CI). I will build milestone by milestone (A → D), with a report at each end.

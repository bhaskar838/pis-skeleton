# Phase 5 Gate — Floor 1c: Databases, Bridge Agent, Legacy
Date: 2026-12-26 | Commits: d20f94f (the plan) to 11bb1d0 (P5-T14) | Tag: v0.5.0 | Reviewer: founder

Plan: `docs/phases/PHASE_5_PLAN.md`, approved 2026-12-24 ("phase 5 go", then "ok app is approved along with phase 5
plan"). Its decisions:
- An app for those whose data is on their own computers only (DCS Bridge); everyone else works on the website.
- Installers signed with a test certificate until the founder buys one, before the first customer installs (P5-Q1).
- Terms accepted for DCS: WiX 7, Microsoft's ODBC Driver 18, SQL Server's and Oracle's free editions for tests (P5-Q2).
- A stand-in for TallyPrime until a real one is recorded (P5-Q3); Windows Server 2022 and 2025 in CI (P5-Q4).
- BigQuery and Snowflake against stand-ins until DCS has accounts (P5-Q5).
- Passwords of databases in an office never reach DCS (P5-Q7); no unencrypted database over the internet (P5-Q8).

The architecture decisions are ADR-0152 to ADR-0193. The work ran on the build server (Oracle ARM64, 2 cores, 12 GB;
Docker is off on the PC) and on GitHub's machines: x86 Linux, where alone a real SQL Server runs, and Windows Server 2022
and 2025, where the installers and Microsoft Access' own drivers are.

## Acceptance criteria

| # | Criterion | Status | Evidence |
|---|---|---|---|
| 1 | An owner installs the agent on Windows 10/11 or Server 2016+ in under 5 minutes, pairs it and sees the Tally companies | 🟡 on Server 2022 and 2025; Windows 10, 11 and Server 2016 by hand, put off at GO (P5-Q4) | `bridge_agent/internal/installed` (ADR-0183), CI's `bridge-installers`: on a computer of its own, the MSI installs, the service runs, the computer is paired with a code, a Tally stand-in is offered and read, the next release is installed over it with the pairing kept, and removing leaves nothing behind. On Windows all of it, building two releases included, took 4 min 42 s. The deb does the same on Ubuntu, the rpm is built and looked into |
| 2 | Tally ledgers and vouchers for 3 financial years land in core via the template | ✅ | `tests/bridge/test_tally_core.py`: two companies with the same books (the corpus' three years) go through the real agent, relay and every worker; core has every voucher and ledger of both once. The journey does it again through S-07: D-07 counts 180 journal entries, 26 ledger accounts and the 26 parties they are, 90 vouchers and 13 ledgers of each company. The Tally is DCS's stand-in, fed with synthetic exports: a real TallyPrime is not checked yet (P5-Q3) |
| 3 | Zero inbound ports needed (documented with a network test) | ✅ | `listens` in `installed_linux_test.go` and `installed_windows_test.go`: with the installed service running and connected, the system's own list of listening sockets holds one of `dcs-bridge`'s, its page on 127.0.0.1. The agent dials out to one address over TLS (the relay's, 443 in a deployment as the spec says, 8443 in dev), by gRPC or a WebSocket through the office's proxy |
| 4 | A DB connector against a 10M-row table runs without degrading the source (respects the chunk size and statement timeout) | ✅ | `connectors/postgres/tests/test_large_table.py`, in CI and on the build server: see *Performance*. One connection, pages of 50,000 rows at the most, no statement near its limit, the owner's programs changing rows meanwhile without waiting. It showed that an owner could not alter a table while DCS read it: since ADR-0192 a table is held for one page, on every engine |
| 5 | Every operator-owned value introduced is a panel setting or listed as deployment-owned (ADR-0011) | ✅ | **Panel settings, 39** (all Wheels): 22 of the Bridge (pairing, offline, job, hours, night, update, spool, CPU, certificate days, where its installers are), 8 of databases (`db_*`), 3 of Tally, 2 of folders, 2 of warehouses, the hourly rule for a computer's sources, the SSH time limit, and the addresses DCS connects from, a setting per region. A release's rollout percentage is staff data in M-06, audited. **Deployment-owned:** the relay's address and certificate, the agent CA's and the release signing keys (KMS), the Authenticode certificate and the packages' GPG key |

## Tests required by §13 P5

| Test | Where | Result |
|---|---|---|
| Databases: a real server per engine with seeded schemas and awkward types; a 10M-row table; DDL and writes impossible | `connectors/{postgres,mysql,mariadb,mongodb,oracle,mssql}/tests`, each calling the database contract suite (`sql/contract_test.py`, ADR-0153): `guards` tries to create, insert, update and delete as a user who may, and nothing it tried lasts. BigQuery and Snowflake against stand-ins (P5-Q14). A property test over every dialect: the statement builder writes one `SELECT` and nothing else | ✅ 8 engines. SQLite has no server: its file is uploaded, or read from a folder in the office |
| The agent reads what the connector reads | `tests/bridge/test_{databases,mysql_databases,oracle_databases,mssql_databases,odbc_databases}.py`: every table, column, key and value compared; `contracts/examples/bridge/*_plans.json` hold both to the same statements | ✅ |
| Bridge: agent and relay together in CI (Linux); a Windows job for the MSI and the service | CI's `bridge`, `agent-windows` and `bridge-installers` (Windows and Ubuntu) | ✅ |
| Tally: a simulator, and a manual check against a real TallyPrime | The simulator `tally-sim` (ADR-0162). **The manual check was put off at GO**, to before the first Tally client (P5-Q3): it needs TallyPrime on a Windows computer of the founder's | 🟡 |
| Security: no untyped job; revoked certificates refused; an update with a bad signature refused; relay isolation between tenants | ADR-0191 names the test of each: `FuzzJob` and `FuzzReadTable`, `test_agent.py`, `internal/update` and `test_update.py`, `tests/isolation/test_bridge_role.py` | ✅ |
| Chaos: agent offline mid-job → spool → resume on reconnect | `tests/bridge/test_chaos.py`: the line breaks and the computer reads on; a relay dies and another goes on; the computer is switched off. 300,000 rows arrive once each time | ✅ |
| Isolation: every new route attacked with another tenant's IDs | `tests/isolation`: 15 new routes, each classified | ✅ 363 passed |
| E2E: onboarding lists Tally and a Postgres database, O-03 shows BRIDGE and DATABASE, the agent pairs, both sync, data in core, the toolkit updates | `tests/e2e/specs/phase5.spec.ts`, with an office beside the stack (`tests/e2e/office`) | ✅ on a fresh system: Phase 5's journey together with Phase 3's, 16 passed, and Phases 0, 2, 3 and 4 with the staff's first login, 25 passed |

## Performance and chaos (P5-T12)

| Measure | Result | Where |
|---|---|---|
| All of a table of 10 million rows in one sync | 4 min 32 s: 36,713 rows/s, 7 MiB more memory. The owner's programs changed 7,545 rows meanwhile; the longest transaction they could have waited for took 1.1 s | `test_large_table.py`, by hand, the build server |
| The same table at its beginning, at its end and by its changes | 37,522 rows/s at its beginning and 37,287 at its end: a page costs the same wherever it is. 3,901 changed rows in 0.2 s; 30 MiB more memory | `test_large_table.py`, CI and the build server |
| An office's table through agent, relay and object store | 300,000 rows, 42 MB, in 6.3 s: 47,704 rows/s; the agent took 82 to 96 MiB at the most over three runs | `test_chaos.py`, the build server |
| The line cut mid-job | read on from what the computer had kept: of 17 MB, 18 MB were sent | `test_chaos.py` |

## Test summary

Run on the build server, 2026-12-26, on P5-T14's tree. The fast gate is CI's lint, type-check, unit, Go and web jobs;
the integration run is CI's python-integration, databases and bridge jobs:

unit: services 3370 ✓, 1 skipped (integration tests deselected) · libraries and floors 5988 ✓ (the 36 connectors 1323,
each at 97.5 to 100 %; the connector SDK 699 at 98.5 %; contracts 488 at 98.9 %; authz 540, vault 66 and the DSL 906 at
100 %; the CBM 414, the model gateway 150, the tool SDK 78 and transform 91 at 99.3 to 99.96 %; common 103 at 97.6 %;
mapping worker 528 at 96.8 %; the acquire worker's part 325 at 98.3 %; sandbox launcher 118 at 98.9 %; the tool runner's
96 at 100 %; reference tools 63) · web 611 ✓ · admin 104 ✓ · ui 11 ✓ · api-client 4 ✓ · cbm 4 ✓
Go: every package of the agent, the relay and the protocol ✓, lint, vulnerabilities and licences ✓ · four fuzz targets,
527,167 inputs ✓ (on P5-T13's tree; no Go file has changed since)
corpus: 141 ✓ · mapping benchmark: 124 ✓ · security: 100 ✓ · tool fixtures: 5 ✓ · connector Bronze: 3 ✓ · connector
contract: 5 ✓ · connector templates: 52 ✓
integration (real Postgres, MySQL, MariaDB, MongoDB and Oracle, RustFS, Temporal's test server, the sandbox images):
services 4491 ✓, 1 skipped, coverage 95 % · databases 84 ✓ · bridge 65 ✓, 7 skipped ·
dsl 468 ✓ · tool SDK 6 ✓ · reference tools 71 ✓ · tool fixtures 1 ✓ · connector templates 5 ✓ · transform 113 ✓ ·
isolation 363 ✓
SQL Server runs on x86 only: its 21 tests and the 7 of the bridge skipped here run on GitHub's machines. GitHub CI is
green on P5-T14's commit (11bb1d0) in all 15 jobs, among them the installers on Windows Server 2022 and 2025 and this
phase's journey beside its office.
E2E, a fresh system on the build server: on P5-T14's tree Phases 2, 3 and 5 with the staff's first login 21 ✓; on
P5-T13's Phases 3 and 5 together 16 ✓, Phases 0, 2, 3 and 4 with the staff's first login 25 ✓, Phase 5 alone 6 ✓, the
demo 6 ✓

The run before it, on P5-T13's tree, had one failure: a test that gave the acquire worker 0.3 seconds to write its jobs,
on a busy server. Four tests guessed like that; they now wait for the jobs, and pass with a worker made a second slower,
where three of the old ones fail.

## Demo script result

`tests/e2e/demo/phase5.demo.ts` (`pnpm --filter @dcs/e2e demo phase5`, by hand) on the build server's stack with the
office beside it, 6 passed in 2 min 30 s:

1. **Arjun Traders**, a wholesaler in India with its books in rupees, signs up and accepts the DPA.
2. **O-02 → O-03:** TallyPrime, Microsoft Access and PostgreSQL. The plan is DCS Bridge for the first two and "Read its
   database" for the third, with "Upload exports" as the other way for each.
3. **S-07:** a pairing code, typed on the computer's own page: connected 3.7 s later. The owner lets DCS read Tally
   there, and S-07 offers its companies 23 s after the code was typed. Both are read from 1 April 2022, 283 rows each.
4. **S-04:** the shop's PostgreSQL through the shop's SSH server: DCS's own key in `authorized_keys`, the server's host
   key compared and confirmed, a user that can only read made with the lines S-04 shows, five tables chosen and read.
5. **D-07 and T-01:** 180 journal entries with 360 lines, 26 ledger accounts, 26 parties and their addresses from Tally;
   60 orders, 60 invoices and 60 payments from the shop. Revenue by Month, locked before, is now a primary tool, 80%
   relevant.
6. **Removed in S-07:** the computer's own page says so 1.6 s after the click. The company's page then says "No longer
   paired. Choose another computer in Settings", and its Sync now is off.

Not as the plan had it: the demo's computer runs Linux, where DCS Bridge does not offer Access files (ADR-0179), so
Microsoft Access stays planned; CI reads one with Windows' own drivers. The shop's customers and its orders' items waited
for a person in D-04; since P5-T14 the items load by themselves (ADR-0193): in the journey's core all 120 of them name one
of the shop's 60 orders.

| Step | Screenshot |
|---|---|
| O-02, the owner's tools | [01](assets/P5/01-o02-tools.png) |
| O-03, the plan | [02](assets/P5/02-o03-plan.png) |
| T-01 before any data | [03](assets/P5/03-t01-before.png) |
| S-07, no computer yet | [04](assets/P5/04-s07-no-computer.png) |
| The computer's own page, not paired | [05](assets/P5/05-computer-not-paired.png) |
| The computer's own page, paired, with Tally | [06](assets/P5/06-computer-paired.png) |
| S-07, the companies open in Tally | [07](assets/P5/07-s07-companies.png) |
| S-08, a company synced | [08](assets/P5/08-s08-company-synced.png) |
| S-04, where the database is | [09](assets/P5/09-s04-where-it-is.png) |
| S-04, the SSH server's host key | [10](assets/P5/10-s04-host-key.png) |
| S-04, the tables | [11](assets/P5/11-s04-tables.png) |
| S-08, the shop synced | [12](assets/P5/12-s08-shop-synced.png) |
| D-07 | [13](assets/P5/13-d07-model.png) |
| T-01 with the shop's payments | [14](assets/P5/14-t01-after.png) |
| O-03, what is done | [15](assets/P5/15-o03-progress.png) |
| S-07, removing the computer | [16](assets/P5/16-s07-remove.png) |
| The computer's own page, removed | [17](assets/P5/17-computer-removed.png) |
| S-08 without its computer | [18](assets/P5/18-s08-no-computer.png) |

Found by the journey and the demo, and fixed in P5-T13:
- **A company's ledgers were lost without a word** when its Tally has no groups of its own. DCS took "no groups" for a
  part that was missing and left the ledgers out, for good. Now they are left out only when the computer said it could
  not read the groups; Tally's own 28 groups are known by name (ADR-0163 §3).
- **S-07 could wait for ever on a computer that was ready.** It was told of a computer's changes once a minute, and never
  of what its owner had just allowed. It now looks again every five seconds while somebody looks at it (ADR-0164 §5).
- S-07 went on showing a pairing code that had been used.
- An empty progress bar was dark, so it read as full, and S-08's freshness badge was stretched over its card.

## Contracts changed
Two new ones, and two that grew by a new version beside the old, which stays valid:
- **Connector Spec v2** (`contracts/connector_spec.v2.json`, ADR-0152): v1's rules and a `database` block. The connectors
  of Phase 4 stay on v1.
- **Bridge Protocol v1** (`contracts/bridge/v1/bridge.proto`, ADR-0157), between the agent, the relay and the acquire
  worker. It has no field for SQL, a command, a path or an address; `contracts/examples/bridge` holds valid and hostile
  messages, and the statements that the agent and the connectors both send.
- **Mapping Spec v3** (`contracts/mapping_spec.v3.json`, ADR-0193): v2 and a reference to another table's record.
- **Ingestion Manifest v2** (`contracts/ingestion_manifest.v2.json`, ADR-0193): v1 and a table's foreign keys. A batch
  without any is still written as v1, which already had the channels `DATABASE` and `BRIDGE`.

Control DB migrations 0027 to 0031: what a database holds (sealed), the Bridge's codes, computers and events, its jobs,
its releases, and the keys to owners' SSH servers. The CBM grew by a minor version: cost centres and Search Console's
rows (ADR-0165). OpenAPI grows:
- **control-api:** a source's tables, server certificate, key pair and SSH host key; the Bridge's pairing codes,
  computers, companies and installers; for staff, the Bridge's fleet and its releases.
- **data-api:** none new.

## Known issues / deferred

| Item | Detail |
|---|---|
| A real TallyPrime | Every Tally test reads DCS's stand-in, whose answers follow Tally's documentation and synthetic exports. A manual check on the founder's computer comes before the first Tally client (P5-Q3, P5-Q13) |
| Windows 10, 11 and Server 2016 | CI installs on Server 2022 and 2025 only. A check by hand on the others comes before the first client installs DCS Bridge (P5-Q4) |
| "Unknown publisher" | The MSI is signed with a test certificate, so Windows warns whoever installs it. The founder buys the certificate before the first client installs (P5-Q1) |
| BigQuery and Snowflake | Tested against stand-ins only; a small real project and a trial account come before the first such client (P5-Q14). The nightly live job names what it cannot reach yet |
| Other ODBC drivers | Tried on Access', SQLite's and PostgreSQL's own drivers. FoxPro, Firebird, Informix, Sybase and others are offered and checked with the first client of each (P5-Q15) |
| Older servers | MySQL before 8.4, MariaDB before 11.8, Oracle before 23ai and SQL Server before 2025 are held to their documentation by stand-ins or not at all. Oracle's own network encryption and Azure SQL are untried |
| Offices' proxies | A name and password only (Basic); a proxy that asks for a Windows sign-in is said so on the agent's page (P5-Q11) |
| Links between tables | A database's own foreign keys link its tables (P5-T14, ADR-0193). Where a database declares none, as Access through its driver, a person adds the link in the Workbench, or Phase 7 finds it. Tally's journal lines are not linked to their voucher and ledger yet: Phase 7's first task (P5-Q18) |
| Deleted records | A voucher deleted in Tally, or a row deleted in a database, stays in core until Phase 7 (P4-Q5, P5-Q12) |
| One very large row | A page ends at its size in bytes, but one row is held whole (P5-Q17) |
| Browser recipes | Phase 6. O-03 names them where nothing else reads a tool |
| Dev stack: Object-Locked test data | Objects that the journeys and the demo wrote stay locked for 30 days; a reset removes the volumes rather than the objects |

## Go / No-Go: ☒ GO ☐ NO-GO   — signed: founder (BHASKAR2411), 2026-12-26 ("yes, close Phase 5 and push the tag", given in the build chat after green CI: run 51910850040 on 11bb1d0; recorded by the builder)

Builder's assessment: four of the five acceptance criteria are met in full with test evidence. The first is met on Windows
Server 2022 and 2025, where CI installs, pairs, updates and removes DCS Bridge in under five minutes; Windows 10, 11 and
Server 2016 need a check by hand (P5-Q4). Every test §13 asks for exists and passes, but for one: the check against a real
TallyPrime (P5-Q3). Every engine whose server DCS can run is read on the real one; BigQuery and Snowflake are read on
stand-ins (P5-Q14).

The runs found faults that the unit tests had missed, all fixed: an owner could not alter a table while DCS read it
(ADR-0192), a company's ledgers were left out without a word, and S-07 could wait for ever on a computer that was ready.

What remains is outside the build: a TallyPrime and a Windows 11 computer, the signing certificate (P5-Q1), and accounts
at BigQuery and Snowflake. Recommendation: GO once the founder has made the two checks by hand or put them off.

At GO: CI run 51910850040 on 11bb1d0 is green in all 15 jobs. The founder put off both checks by hand, each with a limit:
- **A real TallyPrime** (P5-Q3, and with it whether payroll's people come, P5-Q13): before the first Tally client.
- **DCS Bridge on Windows 10, 11 and Server 2016** (P5-Q4): before the first client installs it, as the bought
  certificate is (P5-Q1).

P5-Q1 to P5-Q18 are decided (`docs/OPEN_QUESTIONS.md`): P5-Q18, Tally's records linked to each other, is Phase 7's first
task.

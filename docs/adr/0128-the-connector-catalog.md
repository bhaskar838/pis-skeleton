# ADR-0128: The connector catalog
- Status: Accepted (P4-T2a). Implements plan D11; amends ADR-0126 (the rate-limit override comes with M-04, §6).
  §6's operator values, routes and pages: ADR-0132 (P4-T2b)
- Date: 2026-12-20
- Spec references: §5.3 (the catalog), §11.1 (`connector_catalog`, `catalog_candidate`); Phase 4 plan D1, D11 and
  P4-T2a

## Context
Onboarding (O-02), the Acquisition Router (§5.2, P4-T3) and S-02 all start from one question: what is this system,
and how can DCS reach its data? §5.3 answers it with a catalog: one entry per system, with its channels (API, file,
browser, bridge, database), what its API reaches and misses, and the evidence for that. Plan D11 makes the release's
seed files the truth for that research, checked against a schema, loaded into the Control DB at deploy, and forbids
`FULL` coverage without evidence. The research itself is P4-T1; this task builds the place it lands.

## Decision

### 1. The seed: `catalog/` at the repository's root
`catalog/schema.json` is a catalog entry v1 (JSON Schema 2020-12). It is internal data, not a cross-team contract
(plan D1), so it lives beside its seeds and not in `/contracts`. `catalog/seed/<id>.yaml` holds one system: `id`
(the file's name), `display_name`, `vendor_url` (https), `aliases`, `categories` (a fixed list), `deployment`,
`regions_common`, `channels` (`api` required, with its `coverage`; the others optional), `cbm_template`, `notes`,
and the evidence, `verified_source` and `verified_at`, which come together or not at all. `FULL` needs evidence;
the schema says both.

`control_api.catalog.read` checks every seed against the schema, then what a schema cannot say: the ID is the
file's name, and no name (display name, ID in words, alias, compared with case and width folded and
punctuation as spaces) belongs to two
entries. It reports every problem at once, by file and JSON pointer. A unit test runs it over the release's seeds,
checks that each named connector exists under `connectors/` and each `cbm_template` is a parser family of
`dcs_cbm.templates`.

The image carries the seeds (`infra/docker/python.Dockerfile`: `/app/catalog`, `DCS_CATALOG_DIR`). The two seeds
this task adds, Razorpay and HubSpot, are the connectors DCS ships; both are hypotheses (`PARTIAL`, no evidence)
until P4-T1 checks them against the vendors' documents.

### 2. The tables (Control migration 0023)
`connector_catalog` keeps each entry's document whole (`spec`, jsonb), the SHA-256 of its canonical JSON, and the
columns read from it that queries need: `display_name`, `categories`, `deployment`, `coverage` (the API's),
`connector_id`, `verified_source`, `verified_at`, `names` (lower-cased: display name, ID in words, aliases) and
`search` (a `simple` tsvector over names, categories and the API's objects). Checks repeat the schema's rules that
matter to a reader (`FULL` needs evidence; evidence comes whole). `enabled` is the operator's; `in_release` says
whether the deployed release still carries the entry.

Row-level security, forced: every scope reads; only platform scope inserts or updates. The app role may `SELECT`
and update `enabled` alone; nothing deletes. An entry a release drops keeps its row (`in_release` false), so a
candidate or a plan that names it still resolves.

`catalog_candidate` is a name an organisation typed that the catalog did not know (§11.1): `raw_name`, once per
organisation and `name_key` (the name as a search compares it), a `normalized_guess` (a catalog ID or null), `status` (`new`, `merged`, `researching`, `rejected`). RLS scopes a row
to its organisation; staff read them in platform scope. P4-T3 writes them, M-04 (P4-T2b) triages them.

### 3. Loading at deploy
`control_api.bootstrap` loads the catalog after the migrations, as the owner in platform scope
(`load_catalog`): a new entry is inserted, a changed one (its hash differs) written again, an unchanged one left as
it is, and an entry the release no longer carries is marked out of the release. The load never writes `enabled`.
A seed that fails `read` stops the deploy, as a failed migration does. The test cluster loads the release's seeds
the same way (`testing.bootstrap_cluster(catalog=...)`).

### 4. The API
`GET /v1/catalog` (`sources:read`): entries in the release and enabled. With `q`, by match: the best of a name's
trigram `similarity` and `word_similarity` (so "wombt" finds Wombat, and "helpdesk" a name that contains it) and
the text-search rank, kept when the score reaches `MATCH_FLOOR` (0.3) or the words match; without `q`, by name.
`category` filters, `limit` caps (1 to 200, default 50). `GET /v1/catalog/{id}` returns one entry: channels, the
API's auth, objects, gaps, limits, plan requirements, incremental reads and webhooks, the file formats, and the
evidence. An entry names its `connector` only when this deployment has an active `connector_version` for it, so
the web app never offers a Connect button it cannot keep. `verified` is true only with evidence; the web app shows
the rest as unverified.

`pg_trgm` has been in the Control DB since migration 0001 (a trusted extension), so bootstrap creates nothing new
(the plan expected it to). With a few hundred entries a scan is cheap: there is no trigram index over `names`
(GIN over an array of text has no trigram operator class); one can be added on a derived column if the catalog
grows by an order of magnitude.

### 5. The coverage document
`docs/research/connector_coverage.md` is written from the seeds (`scripts/catalog_coverage.py`, run by `make
codegen`): counts by coverage, verified and hypothesis, and a row per entry. A unit test fails when it differs
from what the seeds give, so the two never disagree.

### 6. What waits for M-04 (P4-T2b)
Plan D11 lists the operator's values as enabled, aliases, notes and rate-limit overrides, all audited. This task
adds only `enabled`, with no route to change it yet. Operator aliases (a candidate merged as an alias), notes and the
rate-limit override come with M-04 as their own columns, so a reload never overwrites them, together with the
routes that change them and their audit events. ADR-0126 §1 said the override would be wired here; it is wired
there.

### 7. The research spike (P4-T1)
Each entry is checked against the vendor's own public pages: its documentation, or a file in the vendor's own
repository (Xero's OpenAPI file) or learning site (Salesforce's Trailhead) where the documentation itself cannot be
read. `verified_source` is the one page that best shows what the API reaches, and the entry says only what pages read
that day state: an object, a filter or a limit that no page read names is left out, or `null`, never filled from
memory. `FULL` means the pages show every business record the product holds reachable with its history; a product
whose pages show only some of them, or only a window of history, is `PARTIAL`, and one whose site names no data API
is `NONE`, with the Bridge or files beside it. A site that refuses automated reading, or renders only in a browser,
leaves its entry a hypothesis: the spike does not work around a refusal. Since hypotheses do not count, the spike
adds systems beyond SPEC §5.3.1 where it must to reach 150 verified entries. A database or warehouse holds the
client's own tables, not a product's records: its API coverage is `NONE` and its `database` channel names the
engine, with how a program reads it (a wire protocol, a driver or an SQL API) and finds changes in its notes.

## Consequences
- The release's seeds are the only source of research data; changing an entry's coverage is a pull request with its
  evidence, reviewed like code. The database cannot drift from them: the app role cannot write those columns.
- An entry stays a hypothesis until it has evidence; P4-T1's spike fills the catalog towards the 150 verified
  entries of the exit criteria, and the coverage document counts only those.
- P4-T3 matches typed names against `names` by trigram and keeps the unknown ones as candidates; P4-T9b and
  P4-T9c draw O-02 and S-02 from these routes.

## Alternatives considered
- **The catalog edited in the database (M-04 as its editor).** Rejected by D11: research data with evidence belongs
  in review, and every deployment would hold a different catalog.
- **The schema in `/contracts`.** No other team reads it; a contract's versioning would slow every research change
  for nothing.
- **A `pg_trgm` index over a joined text column.** Unnecessary at this size; noted in §4 for when it is not.

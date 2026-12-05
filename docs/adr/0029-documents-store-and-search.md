# ADR-0029: The documents store and document search
- Status: Accepted (P1-T7e)
- Date: 2026-12-05
- Spec references: §3 (PostgreSQL with `pg_trgm` and `pgvector`; full-text search), §5.7 ("Documents": "free text →
  `documents` store (searchable, not mapped)"), §11.2 (`documents`: `document`, `chunk` (text + pgvector
  embedding)); ADR-0018 (tenant schema rollout), ADR-0021 (steps after the commit), ADR-0028 (the documents parser
  and its `text` dataset), ADR-0011 (panel settings)

## Context
The documents parser (ADR-0028) writes a document's tables as datasets and its text as one more Bronze dataset,
`text`. That dataset holds every block in reading order, with its page or slide, kind and level. SPEC asks for that
text to be searchable in a `documents` store that is not mapped to the CBM.

Customers search in English, in Indian languages and in a mix of the two (Hinglish). Their text holds names, codes
and amounts that no stemmer knows.

## Decision
### 1. Tenant schema 0003 (`CBM_VERSION` 0.2)
**`documents.document`** has one row per text dataset (`dataset_id` is unique). It holds:
- the batch and the source;
- the file, and the archive member when the document came from an archive;
- the title;
- the unit: `page`, `slide`, or none for flowing documents;
- page, block, chunk and character counts;
- `truncated`;
- the indexer version.

**`documents.chunk`** holds the text in reading order:
- `ordinal`;
- `block`, the block's row number in the text dataset, and `part`, for long blocks cut into pieces;
- `page`, `kind`, `level` and `text`;
- `locator`, the row locator such as `page=2,block=3`;
- `tsv`, a stored column that Postgres generates as `to_tsvector('simple', text)`, with a GIN index.

**Rules:**
- The store is derived from Bronze and can be rebuilt from it. The worker role may write and delete rows; the
  read-only role only reads.
- Chunks are deleted with their document.
- The control worker's rollout upgrades existing tenants, as in ADR-0018.

**Embeddings** (SPEC: "text + pgvector embedding") are not part of this schema. Phase 2 chooses the embedding model,
and with it the vector size (P2-T4). The column comes then. Phase 1 has no model.

### 2. Indexing: `registry.index_documents`
The step runs on the control worker (queue `registry`), which holds the tenant DB credentials.
- **When:** the ingest workflow calls it after `finish(ingested)` and before the profiles, for documents and
  archives only. A `workflow.patched` marker lets runs started earlier replay without it.
- **What:** the batch's datasets that are a document's text: parser `documents/*` and `source_locator.content =
  "text"`, not yet indexed.
- **How:**
  - the text dataset's Parquet parts are streamed with ranged GETs, 1024 rows at a time;
  - chunks go into the table with `COPY`;
  - each document is one transaction. Because `dataset_id` is unique, a retry writes nothing twice.
- **Failure:** the step never fails the run. A document whose text cannot be read (a broken part, missing columns,
  a `bronze_uri` outside the tenant's zone) is left out. The log records the exception type only, and the other
  documents go on.
- **Event:** `documents.indexed` carries the batch, document and dataset IDs and the chunk count.

### 3. Chunks
- **One chunk per block.** A block longer than 4000 characters is cut at a space into parts. The limit keeps each
  chunk well inside Postgres' tsvector limits (16,383 positions, 1 MB).
- **Text is kept as read (D8),** with one exception: control characters become spaces. Postgres cannot store NUL,
  and U+0002 and U+0003 mark the search snippets (§4).
- **Title:** the first `title` block, else the first section heading, up to 512 characters.
- **Page count:** the highest page or slide number.
- **Cap:** each document is indexed up to the panel setting `wheels.documents_index_max_chars`. The default is
  20,000,000 characters (about 10,000 pages); the range is 100,000 to 500,000,000. Past the cap, the document is
  marked `truncated`, and its text dataset still holds everything.

### 4. Search: data-api `/v1/documents`
**Routes:**
- `GET /v1/documents`: newest first, with a cursor and an optional `batch_id` filter;
- `GET /v1/documents/search?q=`: an optional `document_id`, `limit` up to 50, `offset` up to 1000;
- `GET /v1/documents/{id}`: the document and its tables. The tables are the documents parser's other datasets from
  the same file and archive member in the same batch;
- `GET /v1/documents/{id}/chunks?cursor=`: the text in reading order.

**Configuration `simple`:** words are lower-cased and matched whole, with no stemming and no stop words. Every
language and script is treated the same way. An English stemmer would cut names, codes and Hinglish wrongly, and
stop-word lists exist for a few languages only.

With the tenant cluster's `en_US.utf8` character type, Devanagari, Tamil, Bengali and Kannada words stay whole,
vowel signs included. The tests search Hindi, so a cluster whose locale broke such words would fail them.

**Queries** are read as a web search (`websearch_to_tsquery`):
- every word must appear;
- `"quoted words"` must appear together;
- `or` gives alternatives;
- `-word` excludes.

A query with no words finds nothing.

**Ranking:** `ts_rank_cd` (how often and how closely the words appear), then document and order.

**Snippets:** `ts_headline` gives up to two fragments, with the matched words between U+0002 and U+0003. The web
app highlights those parts as text. The markers never come from a document, so no markup is trusted or needed.

**Access:** every route uses `TenantDep` and the tenant's read-only role, and needs permission `studio:read`, like
datasets. The isolation suite classifies the four routes and attacks them with another tenant's document. A
positive control shows that each tenant finds its own words.

### 5. Web: Data Studio → Documents
- Data Studio becomes a section with two pages, Datasets and Documents. The sidebar now opens any section's pages,
  not only Settings.
- **Documents page:**
  - the list of documents, with origin, length and whether the document is fully searchable;
  - a search box. Results show the document's name, origin, page and the highlighted snippet, and link to the hit's
    place;
  - live refresh on `documents.indexed`.
- **Document page:**
  - the tables, linked to their datasets, and the text dataset;
  - "search this document";
  - the text by kind: headings, list items, captions and code. A marker shows where each page or slide starts, and
    an anchor per chunk (`#c-<ordinal>`) lets a search hit open at its place;
  - a notice when the document is only partly searchable.

## Consequences
- **Tests:**
  - chunking: columns, cutting, control characters, the cap, the title;
  - indexing against a real tenant DB and S3: once only, Hindi and English and phrases found, the cap, flowing
    documents and archive members, only a document's text indexed, an unreadable part left out;
  - the migration's tables, grants and generated vector;
  - the routes: list, detail, text, search syntax and paging, roles;
  - the workflow: indexing for documents and archives only, and a failed index never fails the run;
  - the isolation suite;
  - the web helpers, the snippet and text components, and the sidebar section.
- **Panel:** one new Wheels setting, `wheels.documents_index_max_chars`.
- **Contracts:** `dcs_contracts.workflows` gains `registry.index_documents` and its input and result. These are
  workflow names, not a schema under `/contracts`.
- **Not done, and why:**
  - **Embeddings and semantic search:** Phase 2 (§1).
  - **Re-indexing:** documents ingested before this release are not indexed, and nothing indexes a document again
    once its text was left out as unreadable. Production has no such documents yet; in dev, upload the file again.
    A re-index command comes with retention and backfills (Q7).
  - **Prefix, fuzzy and transliterated matching** ("dhanyavad" for "धन्यवाद"): later, with `pg_trgm` or a
    transliteration step.
  - **Search over datasets' cell values:** not part of the documents store.
  - **Per-document access rules:** documents can hold personal data. Like datasets, they are readable by every role
    with `studio:read`. PII rules come with the PII vault in Phase 2.

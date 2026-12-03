# ADR-0017: Ingestion Manifest v1, the first versioned contract
- Status: Accepted (P1-T10)
- Date: 2026-12-04
- Spec references: §0 rule 3 ("contracts are law"), §2 P1 ("unknown in, known out"), §5.7, §17.1 (manifest example),
  Phase 1 plan ("New contract: `contracts/ingestion_manifest.v1.json`"); ADR-0013 (parse sandbox), ADR-0016 (Object
  Lock on landing and Bronze)

## Context
Every acquisition channel (files now; APIs, databases, the Bridge and the browser later) must hand Floor 2 the same
description of what it acquired. §17.1 gives an example, not a schema. Other teams will write connectors against it,
so it needs a machine-checkable definition, a version, and one place where it lives.

## Decision
### 1. Where contracts live and how they change
- `contracts/ingestion_manifest.v1.json` (JSON Schema 2020-12, `$id` `urn:dcs-pis:contract:ingestion_manifest:v1`)
  is the contract. Code validates against this file, not against rules of its own.
- `dcs_contracts` ships a byte-identical copy (`dcs_contracts/schemas/`), because an installed package cannot read the
  repository. `make codegen` refreshes it; a unit test fails when the copy is stale.
- The schema is strict (`additionalProperties: false` everywhere). A misspelt field fails at once instead of being
  dropped silently. The price: adding even an optional field is a new version (`…v2.json`) with an ADR, which is the
  rule CLAUDE.md already states.
- `dcs_contracts.manifest`: `validate_manifest`, `manifest_errors`, canonical `manifest_bytes`, `TypedDict` shapes for
  producers, and `python -m dcs_contracts.manifest FILE...` for other teams.
- **Errors name the JSON path and the rule, never the value**, e.g. `/streams/0/row_count: minimum`. Manifests carry
  file names; error messages end up in logs and in Temporal's history.

### 2. What v1 requires beyond the §17.1 example
- IDs are checked: `batch_id` is a lowercase UUID; `tenant_id` has the platform's fixed form (`t_` + 10 characters).
  `channel` is one of the six codes of §5.1.
- `stream` names the Bronze directory, so it must be safe in object keys (`^[a-z0-9]+([_-][a-z0-9]+)*$`).
- `bronze_uri` ends with `/` (a prefix); `landing_uris` has at least one entry (raw bytes are always replayable).
- Checksums and the schema hash are `sha256:<64 hex>`. `checksums.bronze` is required; `checksums.landing` is optional.
- `source_locator` (files) maps short lowercase keys to strings or integers.
- `consent_record_id` is optional and may be null. **For now it is always null:** consent records arrive with O-04
  (P1-T12b), and the manifest writer will link the active record then. That needs no schema change.

### 3. The file channel's manifest (`ingest.manifest`, after `ingest.parse`)
- One manifest per received file (one batch = one sync run).
- `connector` is the parser and its version (`{"id": "spreadsheet", "version": "1"}`).
- `extracted_at` is when ingestion of the received file began (the run's `started_at`).
- Each extracted table is one `stream`, named by its dataset ID (`t001_members`). Its `source_locator` is the
  parser's locator plus the real file name.
- Built from the parse report (ADR-0013) and the upload row, validated, then stored at
  `tenants/<tid>/bronze/<source>/_manifests/batch=<id>.json` with the tenant's SSE-KMS key and the same compliance
  retention as the data it describes (ADR-0016).
- The bytes are canonical (sorted keys, UTF-8), so a retried activity finds the manifest already stored and adds no
  locked version.
- If our own manifest breaks the contract, that is a bug: the activity fails without retrying, and the run ends as
  `failed`.

## Consequences
- P1-T11a registers datasets from the manifest and the parse report. Later channels only need to produce a valid
  manifest; everything downstream is shared (§11 "why a thin vertical slice first").
- The manifest lives in the immutable zone: it cannot be corrected in place. A wrong manifest means a new batch.
- One more dependency in `dcs_contracts`: `jsonschema` (MIT).

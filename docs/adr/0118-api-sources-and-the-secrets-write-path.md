# ADR-0118: API sources and the secrets write path
- Status: Accepted (P4-T5a1, §7 P4-T5a2). Builds on `dcs_vault`'s envelope encryption (a key per tenant), ADR-0011 (deployment
  values), ADR-0038 (consent), ADR-0116 (Connector Spec v1), ADR-0117 (the acquire worker). P4-T5b adds OAuth sources (the provider's
  sign-in, the code exchanged by the worker), P4-T5c the token lifecycle
- Date: 2026-12-19
- Spec references: §5.5 ("only the acquire worker decrypts source secrets"), §8.8 (credential theft), §14.6
  (isolation tests); Phase 4 plan D4, P4-Q7

## Context
An owner connects an API source by pasting a key, a key pair or a user and password from the vendor's settings.
Those values arrive at control-api, the only service a browser reaches, but §5.5 lets only the acquire worker
decrypt them. If control-api sealed them with the tenant's key itself, it could also open them, and so could anyone
who took over the API process. The plan's D4 (P4-Q7, approved) keeps them out of reach: control-api encrypts each
secret field on arrival to a key only the worker holds, and the worker seals it for good.

## Decision

### 1. Connecting a source: `POST /v1/sources`
Channel `api` only (file sources are made when an organisation is provisioned), `sources:write`, an active
organisation with an accepted DPA. The body names the connector, a name, one of the connector's key auths, its
`settings`, the chosen `streams` (empty: the spec's default ones) and the auth type's `credentials`. The connector is
the newest active version in `connector_version` (the worker records each one it ships when it starts, ADR-0117): the
source keeps the connector's ID, so the next release's version reads it next.

The checks answer 422 `invalid-source` with pointers into the body and the rule broken, never a value: the auth type
is one of the spec's key auths (an OAuth one connects through the provider's sign-in, P4-T5b), the settings fit
`config_schema` (formats included, at most 16 KiB), each stream is one of the spec's and none twice, and the
credentials are the auth type's fields and nothing else, each a non-empty string within its `max_length` that
matches its `pattern` (`dcs_contracts.connector_spec.credential_errors`). A name in use is 409 `source-name-taken`.

The source is written (`active`, `config` = `{auth_type, settings, streams}`, never a secret), then its credential is
stored (§2). A credential that is not stored withdraws the source: it becomes `deleted`, its name is free again, any
row the worker may still have written is removed, and the answer is 503 `credential-not-stored` (sending again is
safe). A deployment without the worker's public key answers 503 `api-sources-unavailable` and writes nothing.

### 2. The write path
- control-api seals the fields (a JSON object) to the worker's **transit key** with `dcs_vault.transit`: an ephemeral
  ECDH key agreement, HKDF-SHA256 (the salt both points, the info `dcs:v1:transit|` and the purpose), AES-256-GCM
  with the purpose as associated data. The purpose is the credential's own: `dcs:v1:<tenant>:source_auth:<source>`.
- It runs `StoreCredentialWorkflow` on queue `acquire` (`wf:credential:<tenant>:<source>.<random>`) and waits at most
  30 seconds. Temporal's history holds the box only.
- The worker (`acquire.store_credential`, `acquire_worker.credentials`) computes the purpose itself from the IDs it
  was given, so a box sealed for another source, tenant or kind never opens; checks that the organisation is active
  and owns the tenant, and that the source is its own (RLS), an `api` source not deleted, of a connector it ships;
  checks the fields against the spec again; and seals them with the tenant's key (`dcs_vault`) into the source's one
  credential of kind `source_auth` (`credential_source_kind_uq`), replacing an earlier one (`rotated_at`). A refusal
  is not retried and names no value; nothing on the way logs a field.
- Opening the box needs the private half, which only the acquire worker's deployment holds (§4). control-api has the
  public half and nothing it could open a stored credential with.

### 3. Changing a source: `PATCH /v1/sources/{id}`
Besides a name and pause or resume, an API source takes new `settings` (all of them, replaced), `streams` and
`credentials`, checked as in §1 against the newest version. A credential is stored **first**, so a change whose
credential is not stored changes nothing (503); a name in use is found before anything is sent. A stored credential
lets a source in `needs_reauth` or `error` run again (`active`, unless the same patch pauses it); without one, those
sources cannot be changed (409 `source-not-editable`). The auth type stays as connected: another way of signing in is
a new source. Settings, streams and credentials on a file source are 422.

### 4. Write-only, and audited without values
No route returns a credential field, secret or not: `SourceOut.api` (`ApiSourceOut`) has the connector, auth type,
settings, streams, whether DCS holds a credential and when it was stored or last replaced. The OpenAPI schema marks
`credentials` `writeOnly`. Validation errors carry the place, message and type, never the input. Audit:
`source.created` (channel, connector, version, auth type, how many streams), `source.updated` (that settings changed,
how many streams, renamed, status), `source.credential_stored` (kind, how many fields, whether it replaced one) and
`source.deleted` with `reason: credential-not-stored` for a withdrawn source. Tests send recognisable values and assert
they appear in no response, log record, audit detail, stored `config`, workflow input or ciphertext.

### 5. The transit key pair is a deployment value
`DCS_ACQUIRE_TRANSIT_PUBLIC_KEY` (control-api) and `DCS_ACQUIRE_TRANSIT_PRIVATE_KEY` (the acquire worker; a secret),
base64 DER (SPKI and PKCS#8), checked to be P-384 when the settings load. `scripts/gen_env.py` makes a matched pair
with `make env`, as it does the cosign pair, and completes the pair together on an existing `.env`; compose gives each
half only to its service. They are deployment values in the panel's catalog (ADR-0011): an operator does not change
them at run time, since a new pair needs both services restarted together. In staging and production the private
half lives in the platform's secret store and reaches only the acquire worker's tasks.

### 6. P-384, not X25519
The plan (D4, P4-Q7) said X25519. The approved-algorithms list this project follows (CNSA 2.0, as of December 2026)
does not include X25519 for key agreement; P-384 ECDH is on it until ML-KEM-1024 is available in the libraries we
use. The construction is
otherwise the plan's: an ephemeral key agreement, HKDF, AES-256-GCM, the private key deployment-owned. Nothing had
been built on X25519. A later move to ML-KEM is a new `INFO` label and a new key pair; boxes live only as long as one
request, so no stored data needs re-encrypting.

### 7. Check, discover and sync (P4-T5a2)
- `POST /v1/sources/{id}/check` (`sources:write`): `CheckSourceWorkflow` on queue `acquire`, waited for (30 s): the
  worker opens the credential as a sync does and runs the connector's `check` behind the egress guard, once (the
  person can ask again). The answer is `{ok, reason}`, a `CheckReason` code, never the vendor's words; audited as
  `source.checked`. A source without a credential is 409 `credential-missing`; a worker that does not answer, 503.
  The check reports only: whether a refused key moves a source to `needs_reauth` is P4-T5c's.
- `POST /v1/sources/{id}/discover` (`sources:read`): the connector's streams (name, title, keys, cursor, default) and
  which the source reads. Connector Spec v1's streams are the spec's own (`RestConnector.discover`), so the newest
  version in `connector_version` answers without asking the vendor; a connector whose streams depend on the account
  (P4-T7c) will discover through the worker.
- `POST /v1/sources/{id}/sync` (`sources:write`, 202): a `queued` run (trigger `manual`), then `SyncSourceWorkflow`
  under the source's one ID (`wf:sync:<tenant>:<source>`, ADR-0117), started after the commit with
  `WorkflowStarter.start_exclusive`: an ID may serve again once its workflow has closed, never while it runs. A run
  already `running`, or `queued` in the last 15 minutes, is 409 `sync-running` with its ID; a sync another way (a
  schedule, P4-T6a) that starts in between ends the new run `cancelled` (`sync_running`), and a Temporal that cannot
  be reached ends it `failed` (`INTERNAL_ERROR`, 503 `sync-not-started`). A paused source, one that `needs_reauth`,
  one without a credential or an organisation without the DPA cannot sync; `full_refresh` names only the connector's
  streams. Audited as `source.sync_requested` (the run, how many streams read again).
- `GET /v1/connectors` and `GET /v1/connectors/{id}` (`sources:read`): each connector at its newest active version,
  with its auth types and their fields (names, titles, whether secret, patterns and lengths), the settings' JSON
  Schema and the streams: what S-03 draws its form from (P4-T9a). The same for every organisation.

## Consequences
- A compromised control-api process sees the fields of the requests it serves while it is compromised, but no stored
  credential: those open only with the tenant's key through the acquire worker's login.
- The acquire worker is now on the path of connecting a source: when it is down, sources cannot be connected or their
  credentials changed (503), though nothing else stops.
- A store that times out may still finish after the answer: the withdrawn source's credential is deleted first, and a
  late write lands on a deleted source the worker refuses to sync.
- S-03's form (P4-T9a) draws from `GET /v1/connectors/{id}` and drives these routes.

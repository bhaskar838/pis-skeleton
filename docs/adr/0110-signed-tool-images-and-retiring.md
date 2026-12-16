# ADR-0110: Signed tool images, and retiring versions and tools
- Status: Accepted (P3-T2b1). Builds on ADR-0085 (the registry, import by digest), ADR-0011 (the control panel),
  ADR-0092 §6 (what asks for an assessment), ADR-0103 (schedules). P3-T2b2 adds the contract test on import and
  publishing; P3-T2b3 the M-09 page
- Date: 2026-12-16
- Spec references: §3 (OCI registry: "Signed (cosign); runner verifies digest and signature"); §7.2 ("tools are OCI
  images in the private registry, signed with cosign"; "the registry validates the manifest schema, signature, ERI
  version compatibility and requirement references"); M-09 ("rollout/retire"); Phase 3 plan D3, P3-T2b

## Context
P3-T2a imports a tool version by digest and checks its manifest, but takes any image the registry holds. Anyone who
can push to the registry could have staff import an image the engine team never built. §7.2 asks for a cosign
signature, and the plan's D3 settles how: `cosign verify --key` with a public key in the panel, a key pair per
environment, keyless signing later.

M-09 also asks for retiring. Nothing could stop a version from running or being offered until now.

## Decision

### 1. What a signature is
Cosign keeps an image's signatures as another manifest in the same repository, under the tag `sha256-<hex>.sig`.
Each layer of that manifest is a "simple signing" payload (`application/vnd.dev.cosign.simplesigning.v1+json`): a
small JSON document whose `critical` part names the signed digest (`image.docker-manifest-digest`), the repository
(`identity.docker-reference`) and the type `cosign container image signature`. The layer's annotation
`dev.cosignproject.cosign/signature` holds an ECDSA signature over the payload's bytes, DER, base64.

`control_api.cosign.verify` accepts an image when one of the first 16 layers meets all of these:
- it is a simple-signing layer with a signature annotation;
- its payload (at most 16 KiB, its digest checked) names this digest and type;
- it names this repository under any registry host (the signer pushes through its own address for the registry,
  `localhost:5000` in dev), with or without a tag;
- its signature verifies with the trusted key.

This is what `cosign verify --key cosign.pub --insecure-ignore-tlog` checks. The transparency log (Rekor) is not
consulted: each environment's key is its own and the check must work offline and in CI. Keyless signing, with Fulcio
certificates and Rekor, can come later (D3). The signature manifest is read like the image (ADR-0085): from the
deployment's registry only, by tag and digest, sizes capped, every blob hashed, and errors that never quote what the
registry sent.

### 2. Keys and hashes
The trusted key is ECDSA on P-256, P-384 or P-521: `cosign.pub` as PEM, or its base64 DER on one line. A signature
is checked with its curve's hash (SHA-256, SHA-384, SHA-512), as Sigstore's verifiers do. Older cosign releases
hashed every ECDSA key with SHA-256, so a P-384 or P-521 signature over SHA-256 is accepted too. We could not
confirm from this repository which hash each cosign release uses for P-384 and P-521; accepting both covers either.
`cosign generate-key-pair` makes P-256 keys; the keys this repository makes are P-384.

### 3. Where the key lives, and who sets it
- **Every environment:** the panel's `electricals.tool_signing_key` (Electricals: Tool signing key). The panel checks
  that a value is a usable public key. Without one, imports answer 503 `tool-signing-key-missing`: fail closed. The
  key is checked before any layer of the image is read.
- **Who may change it:** the setting is guarded (`SettingDef.guarded`). Changing, reverting or resetting it needs
  `platform:secrets:write` (staff admins), though it is readable like any public key. Staff ops import tools, so they
  never choose the key the images are checked with.
- **Dev:** `make env` (`scripts/gen_env.py`) makes a P-384 pair per developer with the standard library alone, as it
  runs before any environment exists. It writes `DCS_TOOL_SIGNING_KEY` (public), which compose gives control-api, and
  `DCS_TOOL_SIGNING_PRIVATE_KEY`, which only `scripts/push_tools.sh` reads. That script signs each reference tool
  after pushing it (`python -m control_api.cosign_testing`, which builds the manifest `cosign sign --key` pushes).
  The private key never reaches a container.
- **Tests:** they trust `cosign_testing.TEST_KEY`, a fixed P-384 key. `FakeRegistry` signs what it serves with it
  unless told not to, and `test_runs_docker.py` signs the reference tools with it.
- **Staging and production:** the pipeline that builds tool images signs them (§15: "build → sign (cosign) → push"),
  and staff admins put that key's `cosign.pub` in the panel.

A version keeps the fingerprint of the key that verified it (`image.signed_by`: SHA-256 of the key's DER), and so
does its import's audit event. After a key changes, staff can still tell which key admitted each version.

### 4. Retiring
- `POST /v1/admin/registry/tools/{tool_id}/versions/{version}/retire` retires one version, from `imported` or
  `published`. It never runs again (runs and schedules take only `imported` and `published` versions), and the
  assessment no longer reads it. The tool's `latest_version` moves to the newest published release left, if any. A
  `rejected` version never ran and stays rejected (409).
- `POST /v1/admin/registry/tools/{tool_id}/retire` retires the tool and every version that could run. A retired tool
  takes no new versions (409 `tool-retired`). Importing a digest it already holds still answers that version.
- Both need `platform:tools:write`, are audited in the platform chain (`tool.version_retired` with the status the
  version had; `tool.retired` with how many versions it retired), and are for good: a retired row stays. Asking
  again answers the row as it is, with no new event.
- After a change, the route asks `AssessAllWorkflow` for every organisation's assessment and `ToolSchedulesWorkflow`
  for every schedule (ADR-0092 §6, ADR-0103), as an import does.

An organisation's activation of a retired tool stays as it is. Its runs are refused because no release is left
(404 for a run asked by hand; a scheduled firing runs nothing). Ending an activation is P3-Q9's.

### 5. The runner and signatures
§3 says "runner verifies digest and signature". The sandbox launcher pulls by digest only (ADR-0086), and a digest
names exactly the bytes that were verified on import. Checking the signature again before each run would add one
thing: refusing a version whose key was revoked after import. Retiring covers that, and it is immediate and
audited. The runner therefore does not read signatures. If keys come to be revoked routinely (keyless signing with
short-lived certificates), checking at run time is reconsidered then.

## Consequences
- An image nobody signed with the environment's key cannot become a tool, whoever can push to the registry.
- One person cannot both choose the trusted key and import with it.
- Staff can take a broken or withdrawn version, or a whole tool, out of every toolkit and schedule at once, and the
  audit chain says who did it and when.
- Existing imports keep working. A version imported before this change has no `signed_by` in its image facts.
- A developer's `.env` needs `make env` once more, for the key pair; compose refuses to start control-api without
  `DCS_TOOL_SIGNING_KEY`.

## Alternatives considered
- **Run the `cosign` binary on import.** It needs a binary in the control-api image and a subprocess on a request
  path, and it fetches more than we need. The format is small and stable, and the same check in Python reads through
  the registry client and caps that already guard the image.
- **Keyless signing now.** It needs Fulcio and Rekor, or a public-good instance reached from every environment, CI
  included. D3 leaves it for later.
- **The key as a deployment setting rather than the panel's.** The panel keeps history and an audit of every change,
  and lets an admin rotate the key without a deploy (ADR-0011).
- **Delete a retired version's row.** Runs, results and audit events point at it; a retired row is cheap.

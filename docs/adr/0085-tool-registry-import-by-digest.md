# ADR-0085: The tool registry: import by digest, the manifest read from the image's layers
- Status: Accepted (P3-T2a). Builds on ADR-0082 (ERI v1 contracts) and ADR-0083 (the tool base image); P3-T2b adds
  signatures, the contract test, publishing and retiring
- Date: 2026-12-12
- Spec references: §7.2 (the registry), §11.1 (`tool`, `tool_version`), §10.1, §9 M-09, §2.6 (the OCI registry);
  Phase 3 plan D2, P3-T2a

## Context
A tool reaches the platform as an OCI image the engine team pushes to the deployment's registry. Staff import a
version from it (M-09); runs, the marketplace and assessment then read the registry, never the image. The import must
learn the tool's manifest (`/dcs/manifest.json`, §17.4) without running anything the engine team wrote, and a version,
once imported, must mean one image forever.

## Decision

### 1. Import by repository and digest, never a tag
`POST /v1/admin/registry/tools` takes `{"repository", "digest"}`; the digest is `sha256:` and 64 hex digits, and a
tag is refused (a tag can move). Only the deployment's registry is asked (`tool_registry_url`, a deployment-owned
value listed in the panel): staging and production reach it over https only, which the import checks (503 otherwise).
Dev and CI run the CNCF Distribution registry (`registry:2`, Apache-2.0) in compose on 127.0.0.1:5000; `make tools`
builds the reference tools, pushes them and prints each as the JSON the import takes. Production uses ECR, with its
token, in P9.

### 2. The manifest comes from the layers, not from running the image
`control_api.oci.read_image` follows the Distribution API: the manifest at the digest (an index picks the Linux image
for this machine's architecture, else the first Linux one: the file is the same in each), the config, then the layers
from the top down until one holds `dcs/manifest.json`, or a whiteout (`dcs/.wh.manifest.json`, an opaque `dcs/`, or
`.wh.dcs`) removed it below. Every manifest and blob is checked against its digest before it is read, and sizes are
capped: 256 KiB for a manifest or index, 1 MiB for the config, 1 GiB per layer and 2 GiB in all, the file itself a
regular file of 256 KiB at most. A layer is read as a tar stream (gzip or plain), spooled to disk past 16 MiB; nothing
is unpacked. Image facts are kept with the version: platform, user, entrypoint and command, environment variable
**names** (never values), layer count and size.

### 3. The manifest must keep to the contract, the CBM and this release's ERI
An ERI other than 1.0 answers 422 `eri-unsupported`; then `manifest_errors` with the CBM's entities and
`engine_api_v1` views from the schema lock this release carries: requirement and relevance paths must be DRP paths,
`reads` must name views that exist. Each broken rule is listed (paths and rules, never values) in a 422
`manifest-invalid`. An image the reader cannot use answers 422 `image-rejected` with the reason; a registry that fails
or refuses answers 502 `tool-registry-unavailable`. No reason quotes what the registry sent.

### 4. A version never changes
`tool_version` (Control migration 0013) holds the tool ID, version (with major, minor, patch and pre-release for
pinning, plan D8), repository, `image_digest` (what was imported: an index or an image; unique), the manifest, ERI
version, image facts, `contract_test` (P3-T2b) and a status: `imported`, then `published` or `rejected` (P3-T2b), and
`retired`. (tool, version) is unique. Importing a digest already imported returns that version (200, `created`
false) without asking the registry; another image under a version already imported is refused (409
`version-exists`). `tool` holds the name and category of the newest version imported, `latest_version` (the newest
published one, set by P3-T2b) and a status. Both are platform tables like the control panel's: every scope reads them
(the marketplace, P3-T9b), only platform scope writes, and the app role cannot delete. Each import is audited in the
platform chain (`tool.version_imported`, the digest and repository in its details).

### 5. Staff routes under `/v1/admin`
`POST /v1/admin/registry/tools` needs `platform:tools:write` (staff_ops, staff_admin); `GET /v1/admin/registry/tools`,
`GET .../{tool_id}` and `GET .../{tool_id}/versions/{version}` need `platform:tools:read` (staff_support too). The
plan named `/v1/registry/tools`; §10.1 lists that path among the organisations' routes ("tool registry (read)"), so
the staff side follows every other staff route under `/v1/admin`, and the organisations' read of published tools
comes with the marketplace (P3-T9b).

## Consequences
- Importing never executes tool code and never trusts a byte it did not hash; a registry that serves other bytes
  under a digest is refused.
- The runner (P3-T7) runs `repository@image_digest`; an index digest lets each node pull its own architecture.
- `control_api/registry.py` was already the raw-data registry, so the module is `tool_registry.py` (the plan's file
  name changes, not its scope). Tests build images in memory (`control_api.oci_testing`) and push them to a real
  `registry:2` over the Distribution API.
- Not here: cosign signatures (D3), the contract test in the sandbox, publish and retire, M-09's page (all P3-T2b);
  registry authentication (ECR, P9).

# Contracts

Versioned contracts shared with other teams and programs (SPEC §0 rule 3, §17): JSON Schemas, and Protocol Buffers for
the Bridge. Each file here is the source of truth for its
contract; code validates against these files, not against its own copy of the rules.

| Contract | File | Since | Python |
|---|---|---|---|
| Ingestion Manifest v1 (§17.1) | `ingestion_manifest.v1.json` | P1-T10, ADR-0017 | `dcs_contracts.manifest` |
| Ingestion Manifest v2: v1 with a stream's `foreign_keys` | `ingestion_manifest.v2.json` | P5-T14, ADR-0193 | `dcs_contracts.manifest` (by `manifest_version`) |
| Business Profile v1 (§7.3) | `business_profile.v1.json` | P1-T12b1, ADR-0038 | `dcs_contracts.business_profile` |
| CBM Field Dictionary v1 (§6.3, §6.4) | `cbm_field_dictionary.v1.json` | P2-T2a, ADR-0042 | `dcs_contracts.cbm_field_dictionary` |
| Mapping Spec v1 (§6.4, §17.2) | `mapping_spec.v1.json` | P2-T9a, ADR-0044 | `dcs_contracts.mapping_spec` |
| Mapping Spec v2: v1 with `unpivot` and `lookups` | `mapping_spec.v2.json` | P2-T5b2, ADR-0065 | `dcs_contracts.mapping_spec` (by `mapping_spec_version`) |
| Mapping Spec v3: v2 with references to other streams' records (`ref_of`) | `mapping_spec.v3.json` | P5-T14, ADR-0193 | `dcs_contracts.mapping_spec` (by `mapping_spec_version`) |
| Data Readiness Profile v1 (§6.11, §17.3) | `drp.v1.json` | P2-T12, ADR-0070 | `dcs_contracts.drp` |
| Tool Manifest v1 (§7.2, §17.4) | `tool_manifest.v1.json` | P3-T1, ADR-0082 | `dcs_contracts.tool_manifest` |
| ToolRunRequest v1 (§7.5, §17.5) | `tool_run_request.v1.json` | P3-T1, ADR-0082 | `dcs_contracts.tool_run_request` |
| InsightResult v1 (§7.6, §17.6) | `insight_result.v1.json` | P3-T1, ADR-0082 | `dcs_contracts.insight_result` |
| Tool Fixture v1 (§7.8): a fixture tenant for `dcs-tool` and the contract test (`empty`, `tenant_a`) | `tool_fixture.v1.json` | P3-T3b1, P3-T3b2, ADR-0109 | `dcs_contracts.tool_fixture` |
| Connector Spec v1 (§5.4): a connector's auth, settings, streams, rate limit and webhooks | `connector_spec.v1.json` | P4-T4a, ADR-0116 | `dcs_contracts.connector_spec` |
| Connector Spec v2: v1 with databases (`database`, `generated_key_pair`, `hostname` settings; the engine `odbc` that only the Bridge reaches, ADR-0180) | `connector_spec.v2.json` | P5-T1a1, ADR-0152 | `dcs_contracts.connector_spec` (by `connector_spec_version`) |
| Bridge Protocol v1 (§5.9): the Bridge Agent, the relay and the acquire worker | `bridge/v1/bridge.proto` | P5-T3a, ADR-0157 | `dcs_contracts.bridge.v1` (generated, with the extra `bridge`); Go: `packages/go/bridge_protocol` |

## Rules

- **Changing a published contract needs an ADR and a version bump.** A new version is a new file
  (`ingestion_manifest.v2.json`); the old one stays until no producer writes it.
- Schemas are strict (`additionalProperties: false`): a field that is not in the schema is an error, so a typo never
  passes silently. Adding an optional field is therefore a new version too.
- `dcs_contracts` ships a byte-identical copy of each file in `packages/py/dcs_contracts/src/dcs_contracts/schemas/`
  (installed packages cannot read this directory). `make codegen` refreshes the copy; a unit test per contract fails when
  the two differ.
- **The Bridge Protocol** is a `.proto` with its rules beside its fields. `make codegen` writes its Go and Python code, and
  CI fails when that differs. Agents already installed read it, so once released it only grows: `buf breaking` checks it
  against `bridge/v1/released.binpb`, written by `scripts/go.sh baseline` at the gate of the release that ships it. A new
  text or bytes field that DCS can send a machine needs its reason in `boundary_test.go`.

`examples/` holds a valid document of each Engine Runtime Interface contract (the SPEC's revenue tool, its request and a
result with every block type), of Connector Spec v1 (Razorpay's) and of v2 (Postgres's). `examples/bridge/` holds the
Bridge Protocol's messages, valid and hostile, the pairing codes' HMAC, and what the logs of every language must redact.
The contract tests check them. `third_party/` holds files of others that ours import, with their licences.

## Validating a file by hand

```sh
uv run python -m dcs_contracts.manifest path/to/manifest.json
uv run python -m dcs_contracts.tool_manifest path/to/tool/manifest.json
uv run python -m dcs_contracts.connector_spec path/to/connector/spec.json
uv run dcs-tool validate path/to/tool/manifest.json   # also checks this release's CBM and ERI
```

The shipped fixture tenants are in `packages/py/dcs_contracts/src/dcs_contracts/fixtures/`; the contract-test suite
that runs tools against them is `dcs_contracts.contract_test` (ADR-0109).

Errors name the JSON path and the rule that failed, never the value (manifests carry file names).

# ADR-0048: The Model Gateway and LLM call metering
- Status: Accepted (P2-T3a)
- Date: 2026-12-08
- Spec references: §6.4 (mapping with an LLM), §8.6 (privacy), §11.1 (`llm_call`), §0 rule 4 (LLM output is a spec,
  never code); Phase 2 plan D3 (the gateway), D4 (no LLM on the execution path), D6 (masking) and question 1 (F2:
  GLM 5 on Bedrock, the same model in every region); ADR-0011 (the control panel), ADR-0012 (regions), ADR-0038
  (`llm_processing` consent), ADR-0044 (the LLM boundary)

## Context
The mapping worker (P2-T6a) asks a model to classify columns and propose field mappings. F2 fixes the model: GLM 5
(`zai.glm-5`) on Amazon Bedrock, called inside the tenant's own region, the same model for every tenant. GLM 5 and
the other F2 candidates have no guaranteed JSON mode, and their Bedrock prices differ by region.

Plan D3 asks for one place that does everything around a model call:
- checks that the organisation allows LLM processing;
- picks the prompt;
- checks the answer;
- counts the call and its cost.

That place must not reach the transform or data path (D4).

## Decision
### 1. A library used only by the mapping worker
- `packages/py/dcs_model_gateway` is a library, not a service. Its dependencies are `dcs_contracts`, boto3,
  jsonschema and PyYAML.
- A second import-linter contract, "Only the mapping worker uses the Model Gateway (D3)", forbids
  `dcs_model_gateway` in every other package and service. The boundary test checks two things:
  - the contract lists every package except the gateway and the mapping worker;
  - nothing but the gateway creates a `bedrock-runtime` client.
- `control_api` holds the Control DB side (section 6) but never imports the gateway. The two sides share only plain
  types in `dcs_contracts.llm`: `LlmCall`, `LlmMode` and `LlmCallStatus`.

### 2. One call: `ModelGateway.ask`
`ModelGateway(provider, policy, meter)` answers `Ask(org_id, task, inputs, route, dataset_id)` in five steps:
1. **Policy.** It reads the organisation's mode (section 6).
   - `off` raises `LlmNotAllowedError`; the caller then uses templates and rules only.
   - `self_hosted_only` raises the same error unless the provider is self-hosted. None is yet (F2).
2. **Prompt.** It loads the task's prompt file (section 3) and fills it with the inputs.
3. **Call.** One model turn through the provider, in the route's region.
4. **Check.** The answer must fit the prompt's schema (section 4).
5. **Meter.** Every provider call becomes one `llm_call` row, whatever happened (section 5).

The result is `Answer(value, prompt_version, model, attempts, tokens_in, tokens_out, cost_micros)`. The value is a
spec fragment that the caller validates again (Mapping Spec v1, ADR-0044). Nothing in the gateway evaluates it.

### 3. Prompts are versioned files
- Each prompt is a file in the package, `prompts/<task>@v<N>.yaml`, with these keys:
  - `task`, `version` and `description`;
  - `max_output_tokens` (1 to 32,000) and `temperature` (0 to 1);
  - `inputs`;
  - the `system` and `user` templates;
  - the answer's JSON `schema` (Draft 2020-12, an object).
- The loader refuses a file in any of these cases:
  - its name does not match the `task` and `version` inside;
  - a key is unknown or missing;
  - a template uses a placeholder that is not a declared input, or leaves an input out;
  - the schema is invalid.
- Templates are filled with `string.Template`, never evaluated.
- A released file never changes. Every row's `prompt_version` (`ping@v1`) therefore names exactly the text that was
  sent. The registry test pins each file's hash; a new wording means a new version.
- The latest version is used unless the caller names one.
- The first prompt is `ping@v1`, a health check with a fixed answer that carries no tenant data. The LLM usage page
  (M-11, P2-T13d) uses it to test a provider. The mapping prompts arrive with P2-T6a.

### 4. Answers are a forced tool call, checked, with one repair
- The request offers one tool, `answer`, whose input schema is the prompt's schema. `toolChoice: any` makes the model
  call it.
- The gateway takes the tool's input; if the model wrote JSON as text instead, it takes that. It then validates the
  answer with jsonschema. The problems are listed as "path: message", at most 20 of them, 200 characters each.
- An answer cut off at `max_output_tokens`, or one with no JSON at all, also counts as a problem.
- A refusal ends the call (`ModelRefusedError`): Bedrock's `content_filtered` or `guardrail_intervened`. It is not
  repaired.
- An answer that does not fit gets **one** repair turn:
  - the model's turn is replayed (text and tool calls only);
  - its tool call gets an error result that lists the problems.

  A second answer that does not fit raises `InvalidAnswerError`. The mapping worker turns both refusals and invalid
  answers into review items (D3, P2-T6a/P2-T8).
- The problems go back to the model and to the caller. They are never logged.

### 5. Providers
- A provider has a `name`, says whether it is `self_hosted`, and implements `complete(ModelRequest) -> ModelReply`.
  A reply holds the tool input or text, a stop reason (`done`, `max_tokens` or `refused`) and the token counts.
- **Bedrock** (the default) uses the Converse API of boto3's `bedrock-runtime`:
  - **Region.** It keeps one client per region and calls in the route's region. It refuses model IDs with a
    cross-region inference-profile prefix (`global.`, `us.`, `us-gov.`, `eu.`, `apac.`, `jp.`, `au.`, `ca.`),
    because those may send data elsewhere.
  - **Limits.** `maxTokens` is always set, from the prompt file. The read timeout is 120 seconds.
  - **Retries.** botocore's adaptive mode makes at most 3 attempts.
  - **Errors.** Throttling, timeouts, outages and connection errors become `ProviderUnavailableError`, which the
    workflow retries later. Anything else becomes `ProviderFailedError`. Both carry the AWS error code, never the
    message text.
  - **Threads.** boto3 is synchronous, so each call runs in a thread.
- **Fake** (dev and CI, SPEC §15) has three modes:
  - a fixed answer;
  - a scripted list of replies;
  - replay of a cassette, keyed by a SHA-256 fingerprint of the request without the region.

  `RecordingProvider` writes cassettes from a live provider, and only with the founder's approval of the spend.

### 6. The Control DB side: policy, meter, route (`control_api.llm.LlmLedger`)
- **Policy.**
  - The platform switch `fuel_lines.llm_enabled` (default on) comes first.
  - Then the mode of the organisation's active `llm_processing` consent (ADR-0038).
  - No consent means `off`.
- **Meter.** `record(LlmCall)` inserts one row in the organisation's scope (`org_tx`).
- **Route.**
  - The organisation's region and the panel's `fuel_lines.mapping_model` give the model and the region.
  - `fuel_lines.llm_prices` gives the price.
  - Any of these stops the call with `RouteError` before it is made:
    - a model the catalog no longer knows (a value stored before a catalog change);
    - a region without a route;
    - a missing or unreadable price.
- The mapping worker passes the ledger to the gateway as its policy and meter, and the ledger's route becomes the
  gateway's `Route(model, region, Price)`. An integration test wires exactly this.

### 7. `llm_call` (Control DB migration 0007)
- **Columns.** SPEC §11.1's columns plus:
  - `region`;
  - `attempt` (1 or 2);
  - `dataset_id`;
  - `error`, the provider's error code, at most 100 characters.
- **Status** is `ok`, `invalid`, `refused` or `error`. Every provider call is a row, including failed and repaired
  ones. A call that ends in a repair therefore leaves two rows.
- **Cost.** `cost_micros` is tokens times the panel's price per million tokens, which comes out in millionths of a
  US dollar, rounded half up. It is an estimate; the AWS bill is the authority.
- **No content.** There is no prompt, input or answer text in the table. The logs carry only the same fields as the
  row.
- **Access.**
  - Row-level security is forced, with the usual org-or-platform scope policy.
  - `dcs_control_app` gets `SELECT` and `INSERT` only, so the table is append-only.
  - The read-only role (`dcs_control_reader`) and the transform role (`dcs_control_transform`) cannot read it.
- **Indexes.** `(org_id, ts DESC)` for the tenant's usage, `ts` for platform reports, and `dataset_id` (partial).
- **A failed insert fails the call.** If the meter cannot write, the error propagates: a call that cannot be counted
  is not trusted.

### 8. Panel settings (Fuel lines)
| Key | Type | Default |
|---|---|---|
| `fuel_lines.llm_enabled` (the platform-wide LLM switch) | bool | on |
| `fuel_lines.mapping_model` (one model for every region, F2) | enum of the four F2 candidates: `zai.glm-5`, `moonshotai.kimi-k2.5`, `deepseek.v3.2`, `minimax.minimax-m2.5` | `zai.glm-5` |
| `fuel_lines.llm_prices` (US dollars per million tokens) | `rates` (new) | Bedrock's list prices on 2026-12-08 |

- **The `rates` type** holds a fixed set of entries, here `<model>/<region>/<in|out>` for every candidate and region:
  24 entries.
  - The panel refuses an unknown entry or a missing one.
  - Each value is a decimal written as text (or a whole number): at least 0, under 1,000,000, at most 6 decimals.
  - It is stored without trailing zeros.
  - The admin console shows one row of inputs per model.
- **`fuel_lines.mapping_effort` is removed.** It was Claude's effort parameter, and GLM 5 has none.
- The candidates and their default prices live in `control_api/config/llm_models.py`. Adding a model or a region
  means adding it there, with its prices.

### 9. The model must run in every active region
Both directions are checked under one advisory lock (`dcs:mapping-routes`), so two staff changes cannot cross:
- **Changing the model.** The panel accepts a mapping model only if it has an in-region route in every active region
  (422 otherwise).
- **Activating a region.** Activation is refused (409) while the mapping model has no route there.

Singapore stays planned: no candidate is local there (F2).

### 10. Left for P2-T3b
- masking (D6) and the prompt scanner;
- the OpenAI-compatible adapter;
- the response cache;
- the per-tenant LLM budget, which also enforces the $70 benchmark cap.

Until masking exists, a caller must pass only metadata or values it has masked itself. No live call carries tenant
data before P2-T3b.

## Consequences
- **The mapping worker's Control DB login.** It needs one that reads consents, org regions and panel values and
  inserts `llm_call` rows. P2-T6a chooses between `dcs_control_app` and a narrower role, as ADR-0047 did for the
  transform worker.
- **Prices.** Staff keep them by hand. A price change applies to the next call (the registry caches values for 3
  seconds) and never rewrites earlier rows.
- **Repaired calls.** Usage reports have to sum both attempts of a repaired call. Each row says which attempt it
  was.
- **Running without a model.** Dev and CI never call Bedrock. The Bedrock adapter is tested with botocore's
  `Stubber`.

## Alternatives considered
- **A `model-gateway` service**: one network hop and one more deployment for a single caller (D3).
- **JSON mode or response formats**: the F2 models do not guarantee them on Converse, while a forced tool call works
  the same way for all four. The schema check stays either way.
- **More than one repair**: each turn costs money and rarely helps. A person reviewing the case is cheaper and
  safer.
- **Writing the meter rows asynchronously** (a queue or a batch): a lost message would be an uncounted call. One
  insert per call is cheap.
- **Prices as constants in code**: they are operator-owned values, so they belong in the panel (ADR-0011).
- **Storing prompts and answers for debugging**: it would put raw tenant data in the Control DB. Cassettes on
  synthetic data serve debugging instead.

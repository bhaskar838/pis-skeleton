# ADR-0056: The OpenAI-compatible adapter, the response cache and the monthly LLM budget
- Status: Accepted (P2-T3b2)
- Date: 2026-12-09
- Spec references: §6.4 (the LLM proposes, metadata and masked samples only), §11.1 (`llm_call`), plan D3 (adapters,
  response cache per tenant, metering) and the panel paragraph (monthly LLM budget per tenant, response cache
  lifetime, provider keys); ADR-0048 (the Model Gateway), ADR-0050 (the mapping worker's Control DB login),
  ADR-0055 (masking)

## Context
P2-T3a built the gateway with two providers, Bedrock and `fake`. Plan D3 names a third, OpenAI-compatible, which
covers vLLM, Groq and a later self-hosted copy of the open model (F2 has none for now). D3 also asks for:
- a response cache keyed by the prompt version, the model and the masked input, per tenant only;
- a monthly LLM budget per tenant: above it, proposals go to review instead.

Masking (ADR-0055) makes equal inputs give equal prompts for one tenant, so a cache can hit.

## Decision
### 1. `OpenAICompatibleProvider`
- **The API.** `POST {base_url}/chat/completions`, over httpx. The request offers one function, `answer`, whose
  parameters are the task's JSON schema; `tool_choice` names it. `max_tokens` is always set, from the prompt file.
- **The answer** is the function's arguments. Text instead of a tool call is read as the answer if it is JSON;
  `finish_reason: length` is a cut-off and `content_filter` a refusal, as with Bedrock. The gateway checks the
  answer against the schema whatever the endpoint did.
- **A repair** replays the assistant's turn, then answers each of its tool calls with a `tool` message listing the
  problems (a `user` message when there was no tool call).
- **Regions.** An endpoint is one deployment, in one place. The deployment says which regions' data may go there
  (`DCS_LLM_ENDPOINT_REGIONS`, required). A request for another region fails with the code `RegionNotServed`
  before anything is sent: the same rule as a Bedrock route, one model per region and never a cross-region hop.
- **The model ID is DCS's own** (the panel's `fuel_lines.mapping_model`, `zai.glm-5`). The endpoint serves the model
  under that name (vLLM: `--served-model-name`), so `llm_call` rows and prices need no second name.
- **Addresses.** `https://` only, or plain `http://` to `localhost`, `127.0.0.1` or `::1` for a local test server.
  The host is parsed, so `http://localhost.example.com` is refused: the key never crosses a network in clear.
- **Errors**, as codes only, never a response body:
  - HTTP 408, 409, 429, 500, 502, 503, 504, 529, timeouts and network failures are `ProviderUnavailableError`
    (the mapping activity asks again later);
  - any other status, and a body that is not a JSON object, are `ProviderFailedError`.
- **`self_hosted`** comes from the deployment (`DCS_LLM_SELF_HOSTED`). Only a self-hosted provider may answer an
  organisation whose `llm_processing` is `self_hosted_only`. F2 has no such model yet, so the default is false.

**The key comes from the deployment** (`DCS_LLM_API_KEY`, a `SecretStr`), not from the panel:
- it goes in the `Authorization` header and nowhere else, and `repr` of the provider never shows it;
- the panel's sealed secrets are platform secrets that the mapping worker's login cannot read (ADR-0050), and
  widening that login is a security decision. P2-Q4 asks whether provider keys should move to the panel; until
  then the deployment holds them, as it holds the Bedrock role.

`DCS_LLM_PROVIDER` picks the provider: `fake` (dev and CI), `bedrock` or `openai_compatible`
(with `DCS_LLM_BASE_URL`).

### 2. The response cache (`llm_response`, Control DB migration 0009)
- **The key** is SHA-256 over the prompt version, the model, the rendered system and user text, the output-token
  limit and the temperature. The user text holds the masked samples, so the key never needs a raw value.
- **Per organisation.** The row's key is `(org_id, key)`, with row-level security forced like `llm_call`. Two tenants
  with the same data get different tokens, hence different keys, and could not read each other's rows anyway.
- **When.** After the prompt is rendered and scanned, and after the `llm_processing` check: a tenant that switched
  the model off gets no cached answers either. A hit is checked against the prompt's schema again; a stale or
  broken row is ignored and the model is asked.
- **What a hit costs.** Nothing: no provider call, no `llm_call` row. `Answer.cached` is true and its attempts and
  tokens are 0.
- **What is kept.** Only an answer that passed the schema, after its call was metered. A write that fails is logged
  (`llm answer not cached`) and the caller still gets the answer.
- **How long.** The panel's `fuel_lines.llm_cache_days` (default 30, 0 to 365). 0 turns the cache off: nothing is
  read or written. Each write deletes the organisation's expired rows; an answer is at most 256 KiB
  (a `CHECK` on the column).
- **Grants.** The mapping worker's login (`dcs_control_mapping`) reads and writes; control-api's own login may read
  and delete (staff reports, and an organisation's deletion cascades).

### 3. The monthly budget
- **The limit** is the panel's `fuel_lines.llm_monthly_budget_usd` (whole US dollars, default 25, 0 to 100,000),
  the same for every organisation.
- **The spend** is the sum of `llm_call.cost_micros` for the organisation in the current calendar month (UTC). The
  prices are the panel's `fuel_lines.llm_prices`, as for metering.
- **The check** runs after a cache miss, before the provider is called. Nothing left raises `BudgetSpentError`:
  no call, no `llm_call` row. A cache hit is still served, since it costs nothing.
- **The overshoot** is at most one ask (the call and its repair), because the check comes before the call and the
  cost is known only after it.
- **In the mapping worker** a spent budget means the rule draft and a version that waits for review: the auto-accept
  threshold is ignored, and the version's notes say `the model was not asked: the organisation's monthly LLM budget
  is spent; the version waits for review`. This is D3's "above it, proposals go to review instead".

### 4. Tests
- The adapter, against httpx's mock transport: the request body, a repair turn, tool calls and JSON text, refusals
  and cut-offs, every error code, regions, the address rule, and that neither `repr` nor an error shows the key.
- The gateway: a hit skips the provider and the meter, a hit that fails the schema is ignored, a spent budget raises
  before the call while a hit is still served, a failing cache write still answers.
- control-api against Postgres: the budget is the panel's less this month's calls; the cache keeps answers per
  organisation for the panel's days; the mapping worker's gateway asks the model once for two equal asks.
- Isolation: one organisation never reads or writes another's `llm_response` rows.
- The boundary test also forbids `chat/completions` on the transform and data path.

## Consequences
- An unchanged dataset mapped again (a nightly re-upload) costs nothing within the cache's lifetime.
- A tenant cannot run up a model bill past the panel's budget by more than one ask; its versions then wait for a
  person, which is slower but costs nothing.
- One budget for all organisations. A per-plan or per-organisation budget would be a later panel setting; the
  check already takes the organisation.
- A new prompt version or a new model misses the cache by design.

## Alternatives considered
- **The OpenAI SDK.** It adds a dependency for one POST and hides the retry policy; httpx is already in the tree and
  lets the gateway own retries and errors.
- **A cache in Redis.** It would be faster, but the Control DB already enforces row-level security per organisation
  and keeps the rows with the metering they belong to; a mapping ask is not latency-bound.
- **Checking the budget after the call** (meter first, then refuse the next one). Same overshoot, but the refused
  ask would already have been paid for.
- **Keys in the panel now.** The plan's panel paragraph puts provider keys among the sealed secrets. That needs the
  mapping login to read sealed secrets, against ADR-0050's narrow grant. Left to P2-Q4.

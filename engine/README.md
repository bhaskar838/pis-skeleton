# Building a tool for the Intelligence Engine

This guide is for the engine team: the people who write the analytics tools that DCS-PIS runs for each business.
It covers everything you need to build a tool, test it on your own machine, and hand it over. You do not need to
read or change the platform's code. The contracts named here are the whole interface.

A tool is three things:

- **a handler**, a Python function written against the Tool SDK;
- **a manifest**, a JSON file that says what the tool needs, what it reads, what it shows and what it may use;
- **an image**: the tool base image, plus your code and the manifest.

The platform's side is called the exoskeleton. It decides which businesses each tool suits and runs the image in a
sandbox. That sandbox has no network except the business's database. The database can be read only through the
`engine_api_v1` views. The exoskeleton then shows what the tool wrote.

The reference tools in [reference_tools/](reference_tools/) are worked examples. Copy freely from them.

## 1. Before you start

- Python 3.12 and [uv](https://docs.astral.sh/uv/).
- A checkout of this repository, for two packages: `packages/py/dcs_tool_sdk` (the SDK and the `dcs-tool` CLI) and
  `packages/py/dcs_contracts` (the contracts, the fixture tenants and the contract-test suite). Run
  `uv sync --package dcs-tool-sdk` once to install them into your environment.
- Docker, to build the image.
- If your tool reads views: a Postgres server whose user may create databases and roles. One line gives you one:
  `docker run --rm -p 5432:5432 -e POSTGRES_PASSWORD=dev postgres:16`
  (DSN `postgresql://postgres:dev@localhost:5432/postgres`).
- [cosign](https://docs.sigstore.dev/cosign/), and the signing key for the environment you deliver to (section 7).

## 2. The contracts

Each contract is versioned, and a version never changes. The JSON Schemas are in
`packages/py/dcs_contracts/src/dcs_contracts/schemas/`.

| Contract | Version | What it is |
|---|---|---|
| Engine Runtime Interface (ERI) | 1.0 | How a run starts, what it sees, how it reports and ends (sections 3 and 4) |
| Tool Manifest | 1.0 (`tool_manifest.v1.json`) | Your manifest (section 5) |
| ToolRunRequest | 1.0 (`tool_run_request.v1.json`) | `/dcs/in/request.json`: the run, its params, the business's locale, the database |
| Data Readiness Profile (DRP) | 1.0 (`drp.v1.json`) | `/dcs/in/drp.json`: counts and coverage of the business's data, never its values |
| InsightResult | 1.0 (`insight_result.v1.json`) | `/dcs/out/result.json`: what your tool shows |
| Tool Fixture | 1.0 (`tool_fixture.v1.json`) | The fixture tenants your tool is tested against |
| Canonical Business Model (CBM) | 0.15 at this writing; it grows by revisions | The entities behind the `engine_api_v1` views. `dcs-tool validate` checks your `reads` against it and names the version |

## 3. Write the handler

A tool is a module with one function marked `@run`. The SDK reads the request, fills in the params' defaults,
gives you the database, checks what you emit and exits with the ERI's code.

```python
"""acme.membership_plans: members by plan."""

from __future__ import annotations

from sqlalchemy import text

from dcs_tool_sdk import Context, InsufficientData, blocks, run

PLANS = text(
    "SELECT coalesce(plan_name, 'No plan') AS plan, count(*) AS members "
    "FROM membership GROUP BY 1 ORDER BY 2 DESC, 1 LIMIT :top"
)


@run
def main(ctx: Context) -> None:
    ctx.progress(10, "counting members")
    with ctx.db.connect() as conn:
        rows = conn.execute(PLANS, {"top": ctx.params["top"]}).mappings().all()
    if not rows:
        raise InsufficientData("Needs at least one membership.")
    table = blocks.table(
        [blocks.column("plan", "Plan"), blocks.column("members", "Members", "number")],
        [dict(r) for r in rows],
    )
    chart = blocks.bar_chart(
        [dict(r) for r in rows], x="plan", y="members", x_title="Plan", y_title="Members"
    )
    ctx.emit([blocks.insight("plans", "Members by plan", [table, chart])])
```

### What `ctx` gives you

| | |
|---|---|
| `ctx.params` | The run's params, with the defaults from your `params_schema` filled in, already checked against it |
| `ctx.db` | A SQLAlchemy engine on the run's own database login. Names resolve in `engine_api_v1`, so `FROM membership` works. Every transaction is read-only, with at most two connections. It is made on first use |
| `ctx.drp` | The business's DRP snapshot as a dict, or `None` when the run has none |
| `ctx.locale` | The business's currency, time zone, number format and fiscal year start. Money in the views is in minor units |
| `ctx.request` | The whole ToolRunRequest: the run ID, the trigger, and your tool's ID and version |
| `ctx.models_dir` | `/dcs/models/<tool_id>/<version>/`, read-only, when the platform supplies model files (stubbed for now) |
| `ctx.progress(pct, msg)` | Progress from 0 to 100, shown live on the run's page |
| `ctx.log(msg, level)` | A line in the run's log (`debug`, `info`, `warning` or `error`) |
| `ctx.artifact(file)` | Where to write a file you will name in `emit(artifacts=...)` |
| `ctx.emit(insights, ...)` | Your result. Call it once, at the end |

Progress and log messages, and every word your tool shows, must never contain a record's values: no names, e-mail
addresses or amounts of one person. Counts and totals are fine.

### Ending a run

| How it ends | Exit code | What the business sees |
|---|---|---|
| `ctx.emit(...)` and return | 0 | The insights |
| `raise InsufficientData("Needs ...")` | 10 | "Needs more data", with your message. Write the message for the business owner |
| Params that break `params_schema` (the SDK checks them), or `raise InvalidParams(...)` | 20 | The run is refused. Never retried |
| Any other exception, or returning without `emit` | 1 | Failed. Retried as `compute.retries` says |
| Still running at `compute.timeout_s` | none (killed) | Timed out. Not retried |

The SDK logs a failure by its exception type and place, never its message. Do not count on an error's words
reaching anyone.

### Results

`ctx.emit` takes a list of insights. Each insight has an ID, a title, an importance and blocks. You can add a
summary, evidence (core record IDs, which the app links to the record) and a confidence. The block builders are in
`dcs_tool_sdk.blocks`:

| Block | Builder |
|---|---|
| `kpi`, `kpi_group` | `blocks.kpi(...)`, `blocks.kpi_group([...])` |
| `timeseries` | `blocks.timeseries({"Revenue": [("2026-01", 1200), ...]}, unit="INR", interval="month")` |
| `table` | `blocks.table(columns, rows)`. A `record` column holds core IDs and links to the record |
| `chart` | `blocks.bar_chart(...)`, or `blocks.chart(spec)` with a Vega-Lite 5 spec from the allowed subset: inline `data.values` only |
| `segment_list`, `forecast`, `anomaly_list`, `recommendation` | `blocks.segment_list`, `blocks.forecast`, `blocks.anomaly_list`, `blocks.recommendation` |
| `narrative` | `blocks.narrative(markdown)`. Markdown without HTML or images |
| `action_proposal` | `blocks.action_proposal(...)` in `emit(action_proposals=...)`, and `blocks.proposal_block(id)` where it shows. People approve or reject it; nothing is ever executed |

Every block type you emit must be listed in the manifest's `outputs`. Artifacts (Parquet, CSV, JSON, model cards)
go to `ctx.artifact("name.csv")`, a flat file name, and are named in `emit(artifacts=[blocks.artifact(...)])`. Each
may be up to 200 MB, within the run's output space. `emit` checks the whole result against InsightResult v1. When it
refuses one, the run fails with the reason in its log.

### What the sandbox enforces

Your tool runs as uid 10001 on a read-only root, with no capabilities. It has:

- `/dcs/in`, read-only;
- `/dcs/out`, the only place it can write, capped in size;
- `/tmp`, a small scratch space from which nothing can be executed;
- no network at all when the manifest reads no views. Otherwise it has only the database, through a relay named `db`.

Its database login can read the views named in `reads` and nothing else. The login exists only while the run does.
Processes and memory are limited: a tool that exhausts its memory is killed. Files in `/dcs/out` that the result
does not name, links, and anything outside `out/result.json` and `out/artifacts/` are never read.

**stdout carries protocol lines only.** The SDK sends `print` to stderr for you. A library that writes straight to
file descriptor 1 breaks the contract (the contract test catches it).

## 4. What one run sees

- `/dcs/in/request.json`: the ToolRunRequest.
- `/dcs/in/drp.json`: the DRP, when the business has one.
- `DCS_DB_DSN`: the run login's DSN, when the manifest reads views.
- `/dcs/models/<tool_id>/<version>/`: model files, read-only.
- `/dcs/out/`: where `result.json` and `artifacts/` go.

Everything else about the business is out of reach.

## 5. The manifest

The manifest is `manifest.json`, built into the image at `/dcs/manifest.json`. Here is the one for the handler
above:

```json
{
  "manifest_version": "1.0",
  "eri_version": "1.0",
  "id": "acme.membership_plans",
  "name": "Membership plans",
  "version": "1.0.0",
  "category": "sales.customers",
  "kind": "analysis",
  "description": "How many members each plan has, largest first.",
  "requirements": { "all": [{ "path": "entities.membership.rows", "op": "gte", "value": 1 }] },
  "relevance": {
    "base": 0.5,
    "factors": [
      { "when": { "path": "business_signals.revenue_model", "op": "contains_any", "value": ["subscription"] }, "weight": 0.2 }
    ],
    "core_for_industries": ["wellness.*", "education.*"]
  },
  "tier_hint": { "primary_eligible": true, "addon_price": null },
  "reads": ["engine_api_v1.membership"],
  "params_schema": {
    "type": "object",
    "additionalProperties": false,
    "properties": { "top": { "type": "integer", "minimum": 1, "maximum": 50, "default": 10 } }
  },
  "outputs": ["table", "chart"],
  "schedule_default": "0 6 * * 1",
  "compute": { "cpu": "0.5", "memory": "256Mi", "timeout_s": 120, "retries": 1 },
  "unlock_hints": { "entities.membership.rows": ["razorpay"] }
}
```

| Field | Meaning |
|---|---|
| `id` | Dotted, lower case, and stable across versions: your namespace, then the tool (`acme.membership_plans`) |
| `version` | Semver. A version never changes once it has been imported. Any change is a new version (section 8) |
| `category`, `kind`, `name`, `description` | How the marketplace lists the tool. `kind` is one of `analysis`, `forecast`, `monitor`, `action`, `utility` |
| `requirements` | What the business's data must have for the tool to run, as tests over DRP paths. While a test fails, the tool is **Locked** for that business |
| `relevance` | How well the tool suits a business: `base`, plus the `weight` of each factor whose `when` holds, from 0 to 1. Below the platform's relevance threshold (35% by default), the tool is not offered at all |
| `core_for_industries` | Industry codes (`retail.kirana`), groups (`retail.*`) or `*`. Only a tool that is core for the business's industry can be **Primary** |
| `tier_hint.primary_eligible` | `false` keeps the tool an add-on (**Secondary**) whatever its relevance |
| `reads` | The `engine_api_v1` views the tool reads. Its login can read these and nothing else. Leave it empty if the tool needs no database |
| `params_schema` | A JSON Schema (draft 2020-12) with `type: object` at the top. Give every property a default: scheduled runs use the defaults |
| `outputs` | The block types the tool may emit |
| `schedule_default` | A cron (five numeric fields, in the business's time zone) for a newly activated tool, or `null` for manual runs only. A business can change it, but not to more often than hourly |
| `compute` | CPU (`500m` or `0.5`), memory (`256Mi`), timeout and retries. The platform's caps are 2 CPUs, 4 GiB, 900 s and 2 retries by default. A manifest above a cap is refused, never cut down |
| `unlock_hints` | For a requirement's path, the connector catalog IDs that can supply it. The app links a Locked tool's missing data to them |

### Conditions

A condition is a test `{ "path", "op", "value" }`, or `{ "all": [...] }`, `{ "any": [...] }` or `{ "not": ... }`.

- **Paths** read the DRP (`entities.invoice.rows`, `entities.invoice.history.months`, `business_signals.revenue_model`,
  `domains.finance`) or the business profile (`profile.industry`, `profile.goals`).
- **Operators:** `eq`, `ne`, `gt`, `gte`, `lt`, `lte`, `in`, `contains_any`, `exists`.
- A path that is missing, or null, fails every test except `exists: false`.

When a requirement fails, the business is told what is missing in words built from your tests ("at least 1 month of
invoice data"), and offered your `unlock_hints`. When a tool is recommended, the factors that held become the
reasons. Your manifest is therefore also what the business reads about your tool.

## 6. Test it on your machine

`dcs-tool` runs your tool exactly as the image will: `python -m dcs_tool_sdk <module>`, in a new process, in a
folder laid out like the sandbox, stopped at your timeout. From your tool's folder:

```sh
dcs-tool validate manifest.json
dcs-tool run acme_tools.membership_plans --fixture tenant_a --pg postgresql://postgres:dev@localhost:5432/postgres
dcs-tool contract-test acme_tools.membership_plans --pg postgresql://postgres:dev@localhost:5432/postgres
```

- **`validate`** checks the manifest against Tool Manifest v1, the CBM and ERI 1.0.
- **`run`** runs the tool once and keeps the run's folder. Use `--params '{"top": 5}'` and `--out DIR`. It prints
  the progress lines, the outcome, the insights and anything that breaks the contract.
- **`contract-test`** is the suite the registry runs when your image is imported. It runs the manifest check, then
  one run against each fixture tenant (`empty`, then `tenant_a`) with the default params, and then params that break
  your schema. Add `--json` for the report.

The fixture tenants ship with the contracts. `empty` has every view and no rows. `tenant_a` is Northwind Fitness, a
gym with members, payments and bookings, taken through the platform's real pipeline. Give `--pg` (or set
`DCS_TOOL_PG`) when your tool reads views. The CLI loads the fixture into a scratch database there, with a login like
a run's, and drops both afterwards.

**The contract test must pass before you hand a tool over.** It fails a run when:

- stdout has a line that is not a protocol line;
- the tool exits 0 without a valid result, or with files in `/dcs/out` the result does not name;
- it exits 10 without saying what is missing;
- it exits 20 on its own defaults;
- the SDK refused what it emitted.

A failure (exit 1) and a timeout keep the contract: they are the ERI's failure paths. Errors are reported as JSON
paths and rules, never as values.

## 7. Build the image and hand it over

Build the tool base image once from this repository's root, then your tool's image on top of it:

```sh
docker build -f infra/docker/tool.Dockerfile -t dcs-pis/tool-base:local .
```

```dockerfile
ARG BASE=dcs-pis/tool-base:local
FROM ${BASE}
COPY acme_tools /opt/tool/acme_tools
COPY manifest.json /dcs/manifest.json
ENV DCS_TOOL_MODULE=acme_tools.membership_plans
```

The base image holds Python 3.12, the Tool SDK, the contracts, SQLAlchemy and psycopg 3, and nothing else. If you
need another library, install it in your image. It must work offline: the sandbox has no network.

Then:

1. **Push** the image to the environment's registry. By convention the repository is `tools/<tool id>`, for
   example `<registry>/tools/acme.membership_plans:1.0.0`. The tag only names the push: everything after it goes by
   digest.
2. **Sign** it by digest with the environment's key: `cosign sign --key cosign.key <registry>/tools/<tool id>@<digest>`.
   An image without a signature by the key the environment trusts cannot be imported.
3. **Hand over** the repository and the digest (`tools/acme.membership_plans`, `sha256:...`).

From there, DCS staff take over in the admin console (M-09, Engine bay):

- **Import:** staff import the image by digest. The registry reads `/dcs/manifest.json` from the image's layers
  without running anything, and checks the signature, the manifest, the CBM and the ERI version.
- **Contract test:** the same suite as `dcs-tool contract-test` then runs, in the real sandbox, against the same
  fixture tenants. A version that fails it is rejected, and the report says why.
- **Publish:** staff publish a version whose contract test passed. Only published versions reach businesses.

Once a version is published, every business's toolkit is assessed again. A tool is Primary, Secondary (an add-on),
Locked or not offered for each business, from your manifest and the business's data alone. A business activates
the tools it wants. Its runs then happen on your schedule, or when someone starts one. Each run shows on the run's
page and in the insights feed.

## 8. New versions, and retiring

- **A version never changes.** To change code, the manifest or the image, push a new image with a new `version` and
  hand over its digest.
- A business that activates a tool is pinned to that version's minor (`1.2`). Its runs always take the newest
  published release in that minor, so a **patch** (`1.2.4`) reaches everyone at once. A new **minor or major** is
  offered to them, but they must activate it again. Keep patches compatible: the same params, the same reads, the
  same outputs.
- Staff can retire a version, or a whole tool, for good. A retired version is never offered, pinned or run again.

## 9. Where to look next

- [reference_tools/](reference_tools/): nine deliberately trivial tools and their manifests. `ref.echo` reads
  nothing; `ref.revenue_by_month`, `ref.customer_count` and `ref.top_products` read views; `ref.fail`, `ref.slow` and
  `ref.insufficient` show the failure paths; `ref.action` emits an action proposal.
- [gate_tool/](gate_tool/): a tool built from this guide alone, as proof that it is enough.
- `packages/py/dcs_tool_sdk`: the SDK (`runtime.py`, `blocks.py`) and the CLI (`cli.py`).
- `packages/py/dcs_contracts`: the schemas, the fixture tenants and the contract-test suite (`contract_test.py`).
- The specification, §7 (the Intelligence Engine) and §17.4 to §17.6 (the manifest, request and result).

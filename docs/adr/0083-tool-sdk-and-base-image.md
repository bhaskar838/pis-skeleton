# ADR-0083: The Tool SDK and the tool base image
- Status: Accepted (P3-T3a). Builds on ADR-0082 (the ERI v1 contracts)
- Date: 2026-12-12
- Spec references: §7.5 (the ERI: exit codes, progress lines, limits), §7.8 (the Tool SDK); Phase 3 plan D5, D6, D12,
  P3-T3a

## Context
The engine team builds tools against the SDK and nothing else (§7.8). A tool runs in a sandbox with a read-only root,
a run-scoped database login and `/dcs/in`, `/dcs/out` and `/dcs/models` mounted (plan D5, D6). The SDK has to turn
that socket into a small API (`run(handler)`, `ctx.db`, `ctx.params`, `ctx.drp`, `ctx.progress()`, `ctx.emit()`),
and do it so that a tool cannot leak a record's values through its logs or its progress channel by accident, and
cannot hand back a result the runner would refuse.

## Decision

### 1. `@run` marks the handler; `python -m dcs_tool_sdk <module>` runs it
`@run` registers the handler for its module and returns it unchanged. Every tool image's entrypoint is
`python -m dcs_tool_sdk`, its `CMD` the tool's module: the SDK imports the module whole, then runs the handler. A
decorator that ran the tool at once would run it before the rest of the module was defined (a helper below the
handler would not exist yet), and importing a tool in a test would start it. Without an argument the module comes
from `DCS_TOOL_MODULE`, so one Dockerfile can build several tools from a build argument (an exec-form `CMD` cannot
expand one). `execute(handler)` runs a handler
directly and returns the exit code (tests, `dcs-tool` in P3-T3b).

### 2. Exit codes and the result file
- **0**: the handler called `ctx.emit` once; the InsightResult is in `/dcs/out/result.json`. §7.5 says "`/dcs/out/*.json`";
  ERI v1 narrows it to that one file. The SDK fills in the envelope (ERI version, run, tool, time), checks the result
  with `result_errors` against the run, the tool and the manifest's `outputs`, and writes it atomically (a `.part`
  file, then a rename).
- **10**: the handler raised `InsufficientData(message)`. The SDK writes a result with status `insufficient_data`,
  no insights and the message (cut to 1000 characters), in place of anything emitted before, so T-05 can say what is
  missing.
- **20**: the params break the manifest's `params_schema` (checked before the handler, top-level defaults filled in),
  or the handler raised `InvalidParams`.
- **1**: anything else: a result that breaks the contract (`ResultError`), a second `emit`, a handler that returned
  without emitting, an exception, an unreadable request, manifest or DRP snapshot, a request for another tool or
  version than the image's manifest.

The runner reads `result.json` only after 0 or 10. The ERI's paths and codes live in
`dcs_contracts.tool_run_request` (`RESULT_FILE`, `MANIFEST_FILE`, `MODELS_DIR`, `EXIT_*`), so the SDK and the
runner (P3-T7b) share one definition.

### 3. stdout carries protocol lines only
`ctx.progress(pct, msg)` and `ctx.log(msg, level)` write the §7.5 lines. While the handler runs, and while its module
is imported, `sys.stdout` points at stderr, so a stray `print` cannot pass for a protocol line. The line format and a
strict parser (`parse_line`) are in `dcs_contracts.tool_run_request`: exactly the documented keys, a known level,
`pct` a whole number from 0 to 100, `msg` within 500 characters, the line within 4 KiB. The runner drops anything
else, so a tool cannot push large or odd values through its progress channel.

### 4. A failure is logged by type and place, never by message
An exception's message can quote a row (a driver error quotes the statement and its parameters). The SDK logs
`failed: <module>.<type> at <file>:<line> <function> < ...`, innermost first, at most 8 frames. Contract errors name
JSON paths and rules (ADR-0082). The messages a tool writes itself (`ctx.log`, `InvalidParams`, `InsufficientData`,
`ctx.progress`) are its own; the SDK's docstrings say they hold counts and names, never record values.

### 5. `ctx.db`: a read-only engine on the run's login
Made on first use from the variable `db.dsn_env` names (`DCS_DB_DSN`): SQLAlchemy 2 on psycopg 3, a pool of one plus
one overflow (the run's login allows two connections, plan D6), and per connection `search_path=engine_api_v1`,
`default_transaction_read_only=on` and `application_name=dcs-tool <id>`. The read-only default tells a tool early;
the login's privileges are the boundary (the integration test lifts the default and still cannot write or read
`core`). Errors about a DSN never repeat it (it holds the password). The engine is disposed when the run ends.

### 6. Artifacts
`ctx.artifact(file)` returns `/dcs/out/artifacts/<file>` for a flat name (ADR-0082's pattern). `emit` checks that each
listed artifact is a regular file there (not a link) within 200 MB (§7.5); the sandbox's size cap on `/dcs/out` is
the hard limit.

### 7. Builders and a harness in the SDK
`dcs_tool_sdk.blocks` builds every block type, insights, evidence, action proposals and artifacts as plain dicts in
the contract's shape (optional keys left out). `dcs_tool_sdk.testing` lays out a sandbox in a temporary folder
(`Sandbox.for_manifest`, `request_for`) and runs a handler there, separating protocol lines from stray output; the
engine team can use it in their own tests, and `dcs-tool run` (P3-T3b) builds on it. The harness points the SDK at
its folder through `DCS_MANIFEST`, `DCS_OUT_DIR` and `DCS_MODELS_DIR`; in the sandbox those are unset and the ERI's
fixed paths apply.

### 8. The SDK stands on the contracts alone
`dcs-tool-sdk` depends on `dcs-contracts`, SQLAlchemy and psycopg. An import-linter contract forbids it every other
first-party package and the LLM and AWS SDKs, so no tool image carries the exoskeleton's services, keys or clients.

### 9. The base image
`infra/docker/tool.Dockerfile`: `python:3.12-slim-bookworm` with a virtualenv holding only `dcs-tool-sdk` and its
dependencies (`uv sync --frozen --package dcs-tool-sdk`, so the lockfile's versions), uid and gid 10001, `/dcs/in`,
`/dcs/out`, `/dcs/models` and `/opt/tool` (on `PYTHONPATH`), entrypoint `python -m dcs_tool_sdk`. A tool image adds
`/dcs/manifest.json`, its code under `/opt/tool` and `CMD ["<module>"]`. CI builds it and checks, on a read-only root
without network, that the SDK imports, that no exoskeleton package is there, and that the bare entrypoint exits 2.

## Alternatives considered
- **A decorator that runs the tool in `__main__`**: shorter, but runs before the module is fully defined, and differs
  between `python -m` and an import. Rejected.
- **Logging exception messages through a redaction pass**: a redactor cannot know which strings are values. Rejected
  for type and place only.
- **pandas or Polars in the base image**: tools differ in what they need; a tool installs its own dependencies on top
  of the base. The reference tools need neither.
- **Several result files** (`/dcs/out/*.json` read literally): one file is simpler to check and to keep atomic.

## Consequences
- A tool is a module with one `@run` handler, a manifest and a two-line Dockerfile on top of the base image.
- The runner (P3-T7b) parses stdout with `parse_line`, maps exit codes with the `EXIT_*` constants and reads
  `result.json` after 0 or 10 only.
- A new ERI version would change these constants, the parser and the SDK together, with a new ADR.

# ADR-0191: What each end of the Bridge may do to the other, held by tests
- Status: Accepted (P5-T11). Builds on ADR-0157 to ADR-0161, ADR-0169 and ADR-0177
- Date: 2026-12-25
- Spec references: §5.9 (the Bridge Agent), §8.8 (Bridge Agent compromise), §13 (Phase 5's security tests)

## Context
Phase 5 put a program of DCS on clients' computers and had DCS sign in to their databases. Two promises carry it: DCS can
only read what an owner offered, even if DCS itself were broken into; and a client's computer, even in the hands of
someone hostile, can harm nobody but its own organisation's data. Each task tested its part. P5-T11 looked for what no
test held yet.

## Decision
### 1. What is held, and where

| Who tries what | What stops it | The test |
|---|---|---|
| DCS sends a job of its own making | typed jobs only: no field for SQL, a command, a path or an address | `boundary_test.go`; **`FuzzJob`** |
| DCS names a table so that a statement says more | names are quoted, values bound or written as digits | `statements_test.go`; **`FuzzReadTable`** |
| DCS asks for what the owner did not offer | the agent looks the resource up in its own settings | `engine_test.go`; `FuzzJob`; `tests/bridge/test_agent.py` |
| Someone sends an update | a signature by a key built into the agent, the file's hash, never an older one | `internal/update`; `tests/bridge/test_update.py` |
| Another organisation's computer | the certificate says whose it is; row-level security under the relay's login | `tests/isolation/test_bridge_role.py`; the relay's `integration` |
| A computer whose pairing was ended | refused at sign-in, cut off at once where it is connected | `TestARevokedAgentIsCutOffAtOnce`; `test_agent.py` |
| Someone tries pairing codes | codes last minutes and work once; tries are counted over every replica | `TestTriesAreCountedOverEveryReplica` |
| A paired computer sends what it likes | every piece and the whole are checked against what was announced, and never unpack into more | `test_bridge_unit.py`, **with pieces and claims made up by the test** |
| An owner's database or SSH server is an address inside DCS | the egress guard checks the address that is connected to, redirects too | `test_egress.py`, `test_tunnel.py`, each connector's tests |
| A secret is told on | no response schema holds one; logs mask them | `test_api_responses.py`; the contract suite; **every test of `tests/bridge`** |
| A new route forgets whose data it is | a route no list names fails the build | `test_tenant_isolation.py` |

In bold is what this task added.

### 2. Two fuzz tests over what DCS can send
`FuzzReadTable` makes up a table, its columns and values, and reads it from a database that has whatever it is asked for.
It reads the same table again with plain letters for each of them. **The statements of the two must be the same**, but for
what is between an engine's own quotes: so nothing a job says is ever read as a word of a statement. That needs no list of
dangerous words, which would always lack one. It covers every engine's dialect and those of ODBC drivers; MySQL's
statements, which hold their values, are read once more to see that each is digits and nothing else.

`FuzzJob` gives the agent any bytes as a job. Only one that is typed throughout, keeps the contract and names something
the owner offers may reach an adapter; every other ends with a reason.

`scripts/go.sh fuzz` runs every fuzz test for a while on inputs of its own making, and CI does so on every push (20 seconds
each). `test` runs their examples alone. Both were tried on broken code: without the doubling of quotes, without the
check of the contract and without the refusal of unknown fields they fail.

### 3. No test of the Bridge passes with a secret in a log
The programs run by `tests/bridge` (`bridge_programs.py`) are told passwords, pairing codes and keys. When one stops, all
it said is searched for every one of them, in whichever test it ran. A check in one test would only have covered what that
test does.

## Alternatives considered
- **A list of words no statement may hold**: it proves nothing about what is not on it, and a table may be named `drop`.
- **Fuzzing for hours in a nightly job**: the space is small (names, values and the shapes of a job) and coverage stops
  growing within seconds. If a finding ever comes from outside, the time is one number to change.

## Consequences
- A new engine's dialect goes into `FuzzReadTable`'s list; a new kind of job is in `FuzzJob` once the contract's examples
  hold one, which a test asks for.

# ADR-0174: The Snowflake connector, and key pairs DCS makes
- Status: Accepted (P5-T1f). Builds on ADR-0173 (warehouses), ADR-0152 (Connector Spec v2, which named
  `generated_key_pair`), ADR-0118 (how a credential is stored) and ADR-0154 (database sources)
- Date: 2026-12-25
- Spec references: §5.6 (direct database connectors), §5.10 (credentials), §8.8 (SSRF), §13 Phase 5; Phase 5 plan D3,
  P4-Q7

## Context
Snowflake is ending sign-ins with a password alone, for programs as for people. What it wants from a program is a key
pair: the program keeps the private half and signs a short-lived token with it, and Snowflake is given the public half.
Asking a shop's owner to make a pair with `openssl` and paste its private half would lose most of them, and that half
would have been in a terminal, a file and a browser before DCS had it.

Snowflake is a warehouse in ADR-0173's sense: no driver, its vendor's HTTPS address, its owner pays. How it charges is
different. BigQuery bills what a query scans; Snowflake bills the time a virtual warehouse runs, a minute at the least.

## Decision

### 1. DCS makes the key pair
A source whose spec offers `generated_key_pair` is made without any credential. The acquire worker makes the pair
(`acquire.make_key_pair`), seals the private half as it seals every credential, and answers the public half. No form,
log, workflow history or route ever holds the private half; nobody has seen it, DCS's own staff included.

- `POST /v1/sources` with that `auth_type` takes no `credentials` (422 if any are sent), and answers
  `database.public_key`. A pair that could not be made withdraws the source, as a credential that was not stored does.
- `POST /v1/sources/{id}/key-pair` makes a new pair in the old one's place, at once: DCS signs in again when the owner
  has run the statement with the new public key. It is audited as `source.credential_stored`, and lets a source that
  waits for a sign-in run again.
- `MakeKeyPairWorkflow` has one ID per source, so two people who ask at once are given the same pair.

**Which public half is shown.** The worker and control-api write in two places, and an answer can be lost between them.
Each pair is known by the moment its private half was stored. The source shows a public key only while that moment is
the one of the credential DCS holds; otherwise it shows none, and the owner makes a new pair. So an owner is never
given a key DCS cannot sign with.

The algorithms are the spec's: `rsa_2048` (Snowflake; the public half as one line of base64) and `ed25519` (an SSH
server's; one line of its `authorized_keys`), which the SSH tunnel (P5-T2b) uses next.

### 2. Signing in
The token is a JWT, RS256, naming the account, the user and the key's fingerprint. Snowflake takes one for a minute
after it was signed, so it is signed again every 30 seconds rather than once a sync. The snippet makes everything the
source needs, and nothing more: a role that may read the one database, a user of the type `SERVICE`, which has no
password and cannot sign in to Snowflake's pages, and a warehouse of its own, the smallest, which stops a minute after
DCS is done.

The owner types their account's identifier. The address asked is always `<account>.snowflakecomputing.com`: a setting
can name another account but no other domain, so nothing DCS signs is sent elsewhere.

### 3. One statement a table
| What is read | How |
|---|---|
| A table a sync reads to its end | one statement, in no order: sorting is time its owner pays for |
| A larger table, or a view (whose size nobody knows) | one statement in its key's order, which the next sync goes on with |
| What changed since the last sync | one statement by the cursor |
| A table whose `LAST_ALTERED` is that of the last sync | nothing: no statement, no warehouse woken for it |

Snowflake keeps a statement's answer for a day, and its parts are read from that. A statement is handed in and asked
after until it is done; one that nobody waits for any more is cancelled, so a sync that was stopped leaves nothing
running at its owner's cost. Dynamic, hybrid and Iceberg tables are always asked: `LAST_ALTERED` is not documented to
move with their rows.

There is no `maximumBytesBilled` here, and no estimate that could take its place. What bounds the cost is the
warehouse: the smallest size, a time limit on each statement (`wheels.db_statement_timeout_s`), once a day by default,
and the owner's own resource monitor, whose limit DCS reports as `cost_limit`.

### 4. Values
How Snowflake writes a date-time depends on its owner's settings, and its documentation describes the default form in
two ways that disagree. So no default is relied on: each date-time is asked for in one fixed form (`TO_CHAR`), in UTC,
and what a statement compares with is written in the same one. `VARIANT`, `ARRAY` and `OBJECT` are JSON text in one
column, as Postgres's `jsonb` is (ADR-0152 §7). Every value of ours travels as a binding, never in the text.

### 5. Names
Snowflake writes names in capitals, which a stream's name cannot have, so nearly every table's stream ends in a hash
of its exact name (ADR-0152 §4). `PUBLIC` is the default schema, as Postgres's `public` is: its tables' streams are
named without it (`orders_24d89888`, not `public_orders_...`). This matters beyond looks: the mapping step reads the
name, and with a schema's name in front (`shop_orders_...`) its confidence in a plain orders table was 0.56, not 0.90.

### 6. Keys
Snowflake keeps a primary key as a note, except in hybrid tables. ADR-0173 §3 applies: a declared key that repeats is
set aside, one the owner named that repeats is refused.

## Consequences
- S-04's form for a source without fields, with its snippet and a button for a new key, is P5-T8c's. Until then only
  the API makes such a source.
- **Not seen against Snowflake itself.** The stand-in answers as Snowflake documents, and some of what DCS relies on is
  not documented: a few error codes, and `SHOW IMPORTED KEYS`, without which a look goes on without the links between
  tables. A trial account is needed to see it (P5-Q14).
- The pair is replaced at once, so a source cannot sync between a new pair and the owner's statement. Snowflake can
  hold a second key for a change without a gap (`RSA_PUBLIC_KEY_2`); DCS syncs once a day and does not need it.
- Snowflake in China has another domain, which this connector does not ask.

## Alternatives considered
- **`snowflake-connector-python`**, Snowflake's own driver: it fetches answers from storage addresses the egress guard
  cannot know in advance, and keeps caches on disk.
- **The owner makes the pair and pastes the private half**: see the context.
- **OAuth**: Snowflake has each customer register DCS in their own account first, which is more work for an owner than
  running the statements they have to run anyway.
- **A programmatic access token**: a secret to paste, which expires, and which a service user may use only once its
  owner has made a network policy.
- **Reading every table in its key's order**, as the other engines do: Snowflake would sort it, at its owner's cost, for
  an answer that comes in one piece anyway.

## Tests
- `connectors/snowflake/tests/test_snowflake.py`: the connector against `snowflake_api.py`, a stand-in that runs the SQL
  it is sent on SQLite and is strict where Snowflake is: the token's signature, issuer and age, one form for each
  date-time, every value bound. The database contract suite runs on it.
- `services/acquire_worker/tests/test_credentials.py`: the pair through the route and the worker's own login; its
  private half is what the shown public half is of; who is refused one.
- `services/control_api/tests/test_database_sources.py`: a lost answer and a late one, a source withdrawn, one that runs
  again, another organisation and a role that may not.
- `tests/connector_templates/test_snowflake.py`: a source made, its snippet run as an owner would, its tables through
  every worker into core, a new pair, and the next sync.

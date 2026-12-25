# ADR-0156: S-04 and the Tables tab
- Status: Accepted (P5-T8a). Builds on ADR-0121 (S-03), ADR-0152 (Connector Spec v2) and ADR-0154 (database sources)
- Date: 2026-12-24
- Spec references: §9 (S-04, S-08, S-09); §5.6; Phase 5 plan, D4 and P5-T8a

## Context
The API connects a database, looks into it and keeps the owner's choice of tables (ADR-0154). The owner needs a page
for it. They may be the business's founder and not its database administrator, they have to make a user that can only
read, and a database may hold five thousand tables.

## Decision

### 1. S-04 is its own page
`/sources/new/database` lists the engines this release ships, those connectors whose spec has a `database` block, and
no others: an engine that cannot be connected is not offered as if it could. `/sources/new/database/{connector}` is the
form. S-03 and its list leave databases out, and each page sends the other's connectors on.

### 2. The snippet is filled in by the browser
The spec's snippet has markers for the user, the password, the database and its schema. The page puts in what the owner
typed as they type it. The password is never sent anywhere to be put into it.

- Names are written as the engine quotes names and the password as it writes text, so a value with a quote in it stays
  a value. Each marker is filled in once: a value that looks like a marker is left alone.
- An engine the page cannot quote for keeps the snippet as the spec has it. Quoting comes with each engine (P5-T8c).
- **Make a strong password** makes one in the browser: 32 letters and digits, which no engine needs escaped. The page
  shows the snippet with the password hidden until asked; copying it copies the password.

### 3. One page from the address to the first sync
Connect creates the source and signs in. A refusal says why in a database's words (`databaseReason`: a certificate, a
port, a grant, never "the app") and opens the settings and the password for correction there; left empty, the user and
password DCS holds stay. Signed in, DCS looks into the database at once, the owner chooses tables, saves, and syncs.
A look that outlasts its request (ADR-0154) is followed every five seconds, for as long as a look may take.

### 4. The table chooser
One component, on S-04 and on S-08's Tables tab.

- A table with a key, once ticked, is read by the column DCS proposes. The owner sees which, may choose another, or have
  the table read whole each sync. Saving confirms it: nothing is read before that.
- A table without a key says so and is read whole. Its columns can be opened, and the owner may mark those that together
  identify a row; then changes can be read by a column too.
- A chosen table that DCS no longer finds is listed apart, and stays chosen until the owner drops it: the API replaces
  the whole choice, so leaving it out in silence would drop it.
- A hundred tables are drawn at a time, with a search over their names; two hundred may be chosen.

### 5. S-08 and S-09 say tables and datasets
For a database, S-08's Streams tab is **Tables** (what is read) and its Tables tab is **Datasets** (what that became in
DCS). S-09 has a line per table, with rows. Schedule, history, pause and the credential are an API source's.

## Consequences
- The page says what this release cannot do yet: SSH tunnels, a certificate of the owner's own and the Bridge come in
  Milestones B and C (P5-T2b, P5-T2c, P5-T8b), and DCS's addresses for a firewall with P5-T2c. (P5-T2c, ADR-0166: the
  addresses are on the page, and another host asks for the user and password again. P5-T8c, ADR-0176: SSH servers,
  certificates, warehouses and every engine's snippet are on it.)
- The password is on the owner's clipboard after a copy, and may stay in their database client's history. A snippet has
  to hold it; the user it makes can only read.
- O-03 and the catalog do not offer the database yet: routing is P5-T9.

## Alternatives considered
- **Filling the snippet on the server:** the password would travel and could be logged, for text the browser can write.
- **Choosing every table by default:** a database holds logs, sessions and other people's passwords. Nothing is read
  unless its owner says so.
- **A wizard over several pages:** the source exists after the first step, so a page left halfway is continued from its
  Tables tab.

## Tests
- `lib/databases.test.ts`: quoting against hostile names and passwords, the password, the reasons' words, the choices.
- `components/database-source.test.tsx`: both components, from the form to the first sync; refusals; a long look; a
  table that is gone; the limits.

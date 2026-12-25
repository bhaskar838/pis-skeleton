# ADR-0176: The pages for every database engine
- Status: Accepted (P5-T8c). Builds on ADR-0156 (S-04 and the Tables tab), ADR-0166 (what a server is trusted by),
  ADR-0173 and ADR-0174 (warehouses, key pairs DCS makes) and ADR-0175 (SSH tunnels)
- Date: 2026-12-25
- Spec references: §9 (S-04, S-08, S-09); §5.6; §5.10; Phase 5 plan, D4 and P5-T8c

## Context
S-04 connected PostgreSQL with a user and a password, straight over the internet, to a server with a public
certificate. The API has since learnt six more engines and four things a person must do for some of them: add a line to
an SSH server and confirm that server's host key, give DCS an authority's certificate or confirm one certificate, sign
in at Google, and give a warehouse the key DCS made. Most owners need none of these. Those who do are often on the phone
with whoever runs their servers.

## Decision

### 1. One form for where a database is
`useWhere` and `WhereFields` (`components/sources/database-connection.tsx`) are the connector's settings and how DCS
gets there: directly, or through an SSH server of the owner's. S-04 uses them to connect and to correct a refusal, S-08
to change a source. A choice the connector's spec does not offer is not shown: a warehouse has no SSH server and no
certificate to choose.

S-08's settings of a database are `DatabaseConnection`, no longer the form an API source has: what they change, and what
has to be done again after, has little in common.

### 2. The credential is asked for again as soon as the host changes
The API sends a stored credential to no other host (ADR-0166 §4), and an SSH server decides what a host's name means
(ADR-0175 §4). `elsewhere` says the same in the browser, while the owner is still typing: the fields for the credential
appear at once, with the reason, instead of a refusal after saving. The API still decides.

### 3. DCS waits where the owner has something to do first
After **Connect**, the source exists. What follows depends on it:

| The way in | What comes next |
|---|---|
| a user and password, or a key the owner has | the sign-in is tested at once, as before |
| an SSH server | the line for `authorized_keys` and the server's host key are shown; the test's button is locked until the host key is confirmed |
| a key DCS made (Snowflake) | the lines that give the key to the vendor are shown, and the owner starts the test once they have run |
| a sign-in at the vendor (BigQuery) | the browser goes to Google's page and comes back to the source, whose Tables tab goes on |

Testing before the owner has done their part would only show a refusal they could do nothing about. A page left halfway
is continued from the source's Settings tab, which has the same cards.

### 4. Trust is a question only when it has to be one
S-04 starts with a public authority and asks for an authority's certificate only if that is chosen. When the test ends
with `tls_failed`, the card of what the server is trusted by opens under it: a public authority, the owner's own, or
this one certificate, which DCS looks at then and shows with its names, dates and fingerprint.

- A host key and a certificate are confirmed the same way: DCS shows the fingerprint, and the command that prints it on
  the server itself. Looking trusts nothing; the button that does says "It is the same".
- Another host key than the one confirmed is said to be that, before anything else.
- A private key pasted beside a certificate is stopped in the browser and never sent.
- Behind an SSH server the first choice is "The SSH connection": the API checks no certificate there unless the owner
  gives one (ADR-0175 §5).

### 5. A new key is asked for twice
The old one stops the moment DCS has a new one, and the owner's server knows only the old one. The button says so and
asks again.

### 6. The snippet, for each engine
Every shipped engine has its quoting in `SNIPPETS` (`lib/databases.ts`), and a test reads every shipped connector's spec
and checks that no marker is left in its snippet and that hostile names stay names.

- Snowflake keeps an unquoted name in capitals, and the connector asks for it so. A plain name is written plainly, and
  any other is quoted exactly.
- BigQuery's snippet is typed into a shell: its values are shell words. A project of a domain (`example.com:shop`) is
  written as its service account's address has it.
- Public halves of keys are put in as they are: they are DCS's own and hold no quote.

### 7. A warehouse in its own words
A warehouse has no port, server or grants in the sense a database has, and is billed. `databaseReason(code, connector)`
asks `WAREHOUSE_REASONS` first, so a refusal speaks of accounts, access and limits, not of ports and certificates. S-04
says before the form that the vendor charges for what DCS asks. S-09 asks for the source when a database's run has a
reason, to know which engine it was.

### 8. The home page
A source that waits for its owner is on H-01 with what to do: sign in again, give the vendor DCS's key again, or look at
an SSH server that showed another host key. The link goes to the Settings tab, where that is done.

## Consequences
- What the forms send is typed by the generated API client, so an engine that ships later needs its quoting, its label
  and, where its reasons differ, its words; no new page.
- The forms have been tested with a stand-in for the API and every engine's real spec, not yet by a person in a browser
  against a running DCS: the phase's journey and demo (P5-T13) do that.
- Fingerprints are compared by eye. The page cannot know whether the owner looked.

## Alternatives considered
- **A page per engine:** seven pages that would differ by a paragraph, and drift apart.
- **A wizard:** as in ADR-0156, the source exists after the first step, so the cards on one page are enough.
- **Trusting the host key or certificate shown first and saying so afterwards:** whoever stands in between on the first
  day would be trusted for good.
- **Asking everybody what to trust the server by:** most hosted databases have a public certificate, and the question
  would stop owners who need not answer it.

## Tests
- `lib/databases.test.ts`: every shipped spec's snippet filled; quoting per engine; what makes another host; host keys'
  commands; certificates read, private keys refused; each engine's reasons.
- `components/database-source.test.tsx`: from the form to the first sync for each way in; the waiting steps and what
  unlocks them; a host key confirmed, and another one later; a certificate looked at and pinned; a new key asked for
  twice; the credential asked for again; S-08's settings; a reader who may only look.
- `lib/home.test.ts`, `lib/sources.test.ts`: the home page's tasks and a warehouse's words on S-09.

# ADR-0143: Freshdesk and Zendesk: tickets at each helpdesk's own address
- Status: Accepted (P4-T7m). Builds on ADR-0116 (the Connector SDK), ADR-0126 (rate limits), ADR-0067 (mapping
  templates)
- Date: 2026-12-22
- Spec references: §5.4, §6.4, R7, §14.2; Phase 4 plan D9, D10

## Context
* **Freshdesk** answers at `https://<domain>.freshdesk.com/api/v2`, an API key as Basic auth's user name. Its ticket
  list filters by `updated_since` and sorts by `updated_at`, 100 a page by the `Link` header; without `updated_since`
  it lists only the last 30 days' tickets; paging past 500 pages is discouraged. Status, priority and source are
  numbers.
* **Zendesk** answers at `https://<subdomain>.zendesk.com/api/v2`; an agent's e-mail with an API token signs in
  (`<email>/token`). Its incremental export (`/incremental/tickets/cursor`) gives every ticket changed since a Unix
  `start_time` (at least a minute old), 1,000 a page, then an `after_cursor` until `end_of_stream`, at 10 requests a
  minute. Its OAuth's addresses and token lifetimes were not settled by the reference DCS read.

## Decision

### 1. Freshdesk (`connectors/freshdesk`)
An API key; the helpdesk's name a setting (`domain`, the address is built from it, `base_for`). One stream, `tickets`:
`updated_since` from the cursor (a first sync from `start_date`, else two years back, so Freshdesk's 30-day default
never applies), oldest change first, 100 a page following `Link` (dlt's `header_link`). A check reads the key's agent.

### 2. Zendesk (`connectors/zendesk`)
An agent's e-mail and API token (`api_key_pair`; OAuth waits); the account's name a setting (`subdomain`). One stream,
`tickets`, by the cursor export: the first request names `start_time` (the cursor, else `start_date`, else two years
back, never within the last minute), the next ones only `cursor` (`ExportPages`), until `end_of_stream`. Deleted
tickets come too, with status `deleted`. The spec's rate is the export's, 10 a minute. A check reads the signed-in
user.

### 3. Templates
A ticket each: its ID as the number, subject, type as the category, opened when created, and the CBM's channel,
priority and status from Freshdesk's codes (2 open, 3 pending, 4 resolved: solved, 5 closed; a helpdesk's own
statuses other) or Zendesk's words (`hold` on hold; `deleted` other; `web` a web form, `voice` phone). Requester,
agent, group and organisation stay in `attributes`; tags are the rules' child tables.

### 4. What waits
Conversations and satisfaction ratings (`ticket_event`, `csat_response`), contacts and companies, Freshdesk's ticket
stats (first response and resolution times cost extra API credits), Zendesk's OAuth and its users' export.

## Consequences
* A large Zendesk account's first sync takes many minutes at 10 requests a minute (1,000 tickets each).
* A Freshdesk helpdesk with more than 50,000 changed tickets in a first sync pages deeper than Freshdesk advises.

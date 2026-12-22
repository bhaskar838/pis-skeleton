# ADR-0142: Mailchimp and Klaviyo: an API key's data centre, and JSON:API resources
- Status: Accepted (P4-T7l). Builds on ADR-0116 (the Connector SDK), ADR-0122 (the OAuth broker), ADR-0067 (mapping
  templates), ADR-0069 (a person's fields protected in core)
- Date: 2026-12-22
- Spec references: §5.4, §6.4, R7, §14.2; Phase 4 plan D9, D10

## Context
* **Mailchimp**'s Marketing API answers at the account's data centre, `https://<dc>.api.mailchimp.com/3.0`, which an
  API key names at its end (`-us21`). Keys never expire and act for the whole account; HTTP Basic takes the key as the
  password. Its OAuth tokens never expire either (no refresh token), and the data centre then comes from a metadata
  call. Lists take `count` up to 1,000 and `offset`; members filter by `since_last_changed`, campaigns by
  `since_send_time`; `fields` limits what is answered; ten connections at once at most.
* **Klaviyo**'s API (`https://a.klaviyo.com/api`, `revision: 2026-10-15`) answers JSON:API: resources with `id`,
  `type` and `attributes`, pages by `links.next`. OAuth needs PKCE, the token endpoint takes Basic auth, refresh tokens
  stay; a private key (`pk_`) also works. Profiles filter by `updated` (greater or less than only) and sort by it.
  The campaign list's channel filter and the events' metric names (a side-loaded resource) were not settled by the
  reference DCS read.

## Decision

### 1. Mailchimp (`connectors/mailchimp`)
An API key only (OAuth waits: tokens that never expire and a data centre from a metadata call fit neither the
provider files' rules nor `BASE_FROM` yet). The key's data centre is the API's address (`base_for`); the key's form is
checked (its letters and digits, then `-usNN`). Two streams, 1,000 a page by `offset` up to `total_items`, `fields`
naming only what the templates and cursors read: `members` of the audience the settings name (`audience_id`), else of
the account's only audience (none: `not_found`; several: `invalid_settings`, the owner names one), every status, by
`last_changed`, with the merge fields `FNAME`, `LNAME` and `PHONE` only; `campaigns` sent, by `send_time`, with their
report summary. A check pings the API.

### 2. Klaviyo (`oauth_providers/klaviyo.yaml`, `connectors/klaviyo`)
The provider: the authorization page at `www.klaviyo.com`, the token and revocation endpoints at `a.klaviyo.com`, PKCE,
the app's secret as Basic auth, static refresh tokens, `profiles:read`. The connector takes OAuth (preferred) or a
private key (`Authorization: Klaviyo-API-Key`). One stream, `profiles`: changed after the cursor
(`greater-than(updated,…)`, the inclusive filter the endpoint lacks), sorted by `updated`, 100 a page by `links.next`,
only the attributes the template reads; each resource's attributes are written beside its `id`. A check reads one
profile.

### 3. Templates
Mailchimp's members and Klaviyo's profiles are people (`person`): e-mail, names (empty text is unknown), phone, and
for a Mailchimp member whether they agreed to marketing (`subscribed`); their personal fields are protected in core as
any person's are (ADR-0069). Mailchimp's campaigns are `email_campaign`s: title, subject line, send time, e-mails sent.

### 4. What waits
Mailchimp's OAuth, its e-mail activity (opens and clicks per member, `email_event`) and ecommerce data; Klaviyo's
campaigns and events (opens, clicks, orders) once their filters and metric names are checked against an account, and
its consent (subscriptions).

## Consequences
* A Mailchimp key gives DCS the whole account's access; the owner is told to make one for DCS alone (S-03's help).
* An account with several Mailchimp audiences names one per source.

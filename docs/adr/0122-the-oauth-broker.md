# ADR-0122: The OAuth broker
- Status: Accepted (P4-T5b1; §8 and §9 P4-T5b2). Builds on ADR-0004 (an in-house broker), ADR-0011 (panel and deployment values), ADR-0116
  (Connector Spec v1: an `oauth2` auth names a provider), ADR-0117 (the acquire worker and its egress guard), ADR-0118
  (the transit key and the secrets write path). P4-T5b2 adds the vendor simulator, S-03's sign-in button and the web
  app's `/oauth/callback`; P4-T5c the token lifecycle (refresh, probe, `needs_reauth`). Amended by ADR-0130 §1-§2:
  a provider keeps named fields of the token answer (an account's API address) and may be regional (the callback
  names the account's server, where the code is exchanged and every refresh goes)
- Date: 2026-12-20
- Spec references: §5.5 ("provider configs live in `oauth_providers/*.yaml`"; only the acquire worker decrypts source
  secrets), §8.8 (credential theft), §11 (`GET /v1/oauth/{provider}/start`, `GET /v1/oauth/callback`), §14.6 (isolation
  tests); Phase 4 plan D4, D5, P4-Q2

## Context
Some vendors offer no API key, or only an OAuth app for a third party such as DCS. The owner then signs in at the
vendor, which sends them back with a code; the code is exchanged for tokens with the app's client secret. Three
things must hold. The tokens and the app's secret are opened only by the acquire worker (§5.5, plan D4), as a key
source's credential is (ADR-0118). A code must not be usable by anyone but the person who started the sign-in, for
the source they started it for, once. And nothing the vendor sends back, its words included, may land in a log or a
response, since an error description can echo the code.

## Decision

### 1. Provider files, in the Connector SDK
`dcs_connector_sdk/oauth_providers/<provider>.yaml`, one per provider, checked by an internal schema
(`urn:dcs-pis:internal:oauth_provider:v1`, not a versioned contract: the files ship with the code that reads them)
and by rules the schema cannot say: the file is named after its provider, every address is https, `refresh: none`
needs a token lifetime. A file gives the sign-in and token addresses, PKCE or not, how the app's secret is sent (the
form, or HTTP Basic), refresh semantics (`none`, `static`, `rotating`), the scope separator, base scopes and scopes per
connector and stream, extra sign-in parameters, a default access-token lifetime and a revocation address. The files
live in the SDK because control-api (the sign-in address) and the acquire worker (the exchange) must read the same
ones, and the SDK is already a dependency of both; a separate package would need its own wiring in the Dockerfile,
Makefile, CI and gate for a directory of YAML. D5's probe address is not needed: the probe is the connector's own
check (ADR-0123 §3).

HubSpot is the first (`hubspot.yaml`): the dated token endpoint HubSpot's migration guide names, the secret in the
form, a refresh token that does not change, 30-minute access tokens, no PKCE (HubSpot documents none for public apps).
Its scopes per stream are P4-T7b's connector's; DCS has no HubSpot app yet (P4-Q2), so they are written from the
reference until it does.

### 2. The apps are panel settings
Each provider gets two settings under Electricals, generated from the provider files: `electricals.oauth_<p>_client_id`
(a string, guarded: staff admins only, as the tool signing key is) and `electricals.oauth_<p>_client_secret` (a
secret, sealed with the platform key). A provider without its client ID cannot be signed in to: start answers 503
`oauth-app-missing`; without its secret, the exchange answers `app_missing`.

The acquire worker's login reads them, and no other platform secret: Control migration 0020 grants
`dcs_control_acquire` `SELECT` on `platform_secret` with a restrictive policy
`key ~ '^electricals\.oauth_[a-z][a-z0-9_]*_client_secret$'` on top of the table's platform-only one. Its
`ConfigRegistry` is values-only with `secret_prefix="electricals.oauth_"`: it loads only those rows (the prefix's `_`
matched literally) and refuses `secret()` for any other key. control-api never opens them.

### 3. An OAuth source is connected without fields
`POST /v1/sources` takes `auth_type: oauth2` when the connector's spec has an `oauth2` auth; `credentials` is then
empty (any field is 422 `/credentials: an OAuth source signs in at the vendor, never with fields`) and the body may
leave it out. The source is created `needs_reauth`: it cannot sync (409 `source-needs-reauth`) or be edited until its
sign-in stores tokens. The auth-type error for a connector without the auth now reads "not one of the connector's
auths".

### 4. Start: `GET /v1/oauth/{provider}/start?source_id=`
`sources:write`, an active organisation. The provider must be one this release ships (404), the source one of the
organisation's API sources (404 otherwise, before anything about the app is said) whose auth type is `oauth2` and whose
connector names this provider (409 `not-an-oauth-source`). Then:
- an `oauth_state` row (Control migration 0020, RLS by organisation): its ID (random), the organisation, the person,
  the source, the provider, the callback address, ten minutes' expiry, `used_at` empty. The organisation's expired
  rows are deleted in the same transaction;
- with PKCE, a verifier from the system's random source (64 characters), sealed at once to the acquire worker's
  transit key for `dcs:v1:<tenant>:oauth_verifier:<state id>` (ADR-0118's construction); only the box is kept, which
  control-api cannot open. The S256 challenge goes in the address; `plain` is never sent;
- the scopes: the provider's base scopes and those of each chosen stream (the spec's default streams when none was
  chosen), sorted;
- the state the vendor carries: `v1.<claims>.<signature>`, base64url, the claims being the row's ID, organisation,
  person, source, provider and expiry, signed with HMAC-SHA256 under the deployment's `oauth_state_secret` (§7) with a
  domain label. The row makes it single use; the signature lets the callback refuse a forged state before reading
  anything;
- the answer `{authorize_url, expires_at}`; the web app sends the browser there. Audited as `source.oauth_started`
  (provider, how many scopes).

The plan's D5 binds the state to "the session". It is bound to the person: the callback needs that person's own
signed-in session (§5), and a person's sessions are equally theirs.

### 5. Callback: `GET /v1/oauth/callback?state=&code=` or `&error=`
The vendor sends the browser to the web app's `/oauth/callback` (P4-T5b2), which calls this route with the person's
own session (`sources:write`). The checks, in order:
1. The signature, the version and the size (at most 1024 characters; a longer one is 422). A state whose signature
   fails, that names another organisation or another person, or whose row does not exist or names another source or
   provider, is 400 `oauth-state-invalid`: the same answer each time, logged without the state, so a forged or
   borrowed state learns nothing and changes nothing (the row stays unused for its owner).
2. Expiry: 400 `oauth-state-expired`, audited as `source.oauth_refused` (`state_expired`).
3. Single use: the row is read `FOR UPDATE` and marked used in that transaction, before the code goes anywhere; a
   second callback is 400 `oauth-state-used`.
4. The source still exists (404).

From here on (and for an expired state) the problem carries the source's ID as `source_id`: the state is known to be
the caller's, so the web app can return them to the source. An invalid state never names one.

5. The vendor's refusal (`error=`): 400 `oauth-denied` with `reason`, the error only when it is one of RFC 6749
   §4.1.2.1's codes, else `other`; never the description. Audited (`vendor_<reason>`).
6. The code: present, at most 2048 printable characters without spaces, else 400 `oauth-code-invalid`.

The code is sealed to the transit key for `dcs:v1:<tenant>:oauth_code:<source>`, and `ExchangeCodeWorkflow` runs on
queue `acquire` (`wf:oauth:<tenant>:<source>.<state>`, waited for up to 30 seconds) with both boxes, the state's ID
and the callback address the vendor was given. A refusal is 409 `oauth-not-completed` with the worker's reason code
(`unavailable` when the worker does not answer), audited; the source stays as it was and a new sign-in starts again.
On success the answer is the source (`SourceOut`); a `needs_reauth` or `error` source is `active` again. Audited as
`source.credential_stored` (kind `oauth_token`, provider, whether tokens were replaced) and `source.updated`. No
response, log line or audit detail holds a code, a state, a verifier or a token.

### 6. The exchange: `acquire.exchange_code`
The worker computes each box's purpose itself, so a box sealed for another source, sign-in, tenant or kind never
opens; checks that the organisation is active and owns the tenant, that the source is its own (RLS) and an API source
of a connector it ships whose spec names the provider and whose auth type is `oauth2`, and that a PKCE provider's
sign-in holds a verifier. Those refusals are `SyncRefused`, not retried, worded without values.

The exchange is Authlib's `OAuth2Session` (ADR-0004: the library's grant handling, not our own) with the app's ID and
secret, on a session behind the egress guard: the provider's token host only, public addresses (the simulator's host
only where `acquire_private_hosts` allows it, never in staging or production), no redirects, no proxy from the
environment. What comes back is a reason code: `code_refused` (`invalid_grant`), `app_refused` (`invalid_client`,
`unauthorized_client`), `app_missing`, `unreachable`, `blocked_address`, `vendor_error` (anything else, an answer that
is not a bearer token included). The answer is kept as a `TokenSet` (access token, refresh token, expiry from
`expires_in` or the provider's lifetime, granted scope), sealed with the tenant's key as the source's one
`oauth_token` credential, replacing an earlier one in place (`rotated_at`), its expiry in `credential.expires_at` for
P4-T5c's refresh.

### 7. Deployment values
`DCS_OAUTH_STATE_SECRET` (control-api; at least 32 characters; `make env` makes one; empty: start and callback answer
503 `oauth-unavailable`) and `DCS_OAUTH_CALLBACK_URL` (empty: the web address with `/oauth/callback`), both in the
panel's catalog as deployment-owned (ADR-0011). Each vendor's app must register exactly that callback address.

### 8. The vendor simulator (P4-T5b2)
`dcs_connector_sdk.simulator`, a standard-library server (`python -m dcs_connector_sdk.simulator`, compose's
`vendor-sim` on port 8090), stands in for every vendor in the local stack, CI and the demo:
- a mock authorisation server per provider file: `GET /oauth/<provider>/authorize` checks what a vendor checks (`code`,
  the simulator's own client ID, a callback address, a state, S256 PKCE where the provider takes it) and shows Allow
  and Deny; `POST /oauth/<provider>/token` exchanges a code once, bound to its client, callback address, scope and
  challenge, within five minutes, and refreshes by the provider's semantics (a static refresh token stays; a rotating
  one is replaced and the old one refused); `POST /oauth/<provider>/revoke` and `POST /_sim/revoke?provider=` revoke one
  token or all of a provider's (P4-T5c's "revoked at the vendor");
- the connectors' cassettes (`connectors/*/cassettes/*.json`) served as their APIs under `/api/<connector>`, each
  interaction answering any number of times whatever the sign-in, except a bearer token it issued that was revoked or
  expired (401 `invalid_token`). A request no cassette holds is 501. It logs method and path only, never a query or a
  body.

Two deployment values point at it: `DCS_VENDOR_SIMULATOR_URL` (where the services reach it) and
`DCS_VENDOR_SIMULATOR_PUBLIC_URL` (where a browser does; empty: the same). Set, control-api's start sends the browser
to the simulator's sign-in page with the simulator's app, and the acquire worker exchanges codes at its token endpoint
with the simulator's app and gives every connector `ResolvedConfig.base_url` at `/api/<connector>` plus the vendor
address's own path, so the paths a connector asks for are its cassettes' paths. The worker reaches the simulator only
because its host is in `acquire_private_hosts`. Staging and production refuse both values, as they refuse
`acquire_private_hosts`; a tenant never chooses any of them. The panel's apps stay real vendors' apps: with the
simulator named they are not read.

### 9. The web app
S-03 offers "Sign in with <provider>" beside the key auths: the source is created without a credential
(`needs_reauth`), the `startSignIn` server action asks control-api to start the sign-in, and the browser goes to the
answer's address (http or https only). The provider sends it back to `/oauth/callback`, a route handler that passes the
state, the code and OAuth's error, nothing else, to control-api with the person's own session and the selected
organisation, then answers 303 to the source (`?signin=ok`, or the outcome and a reason code), or to S-01 when the
answer names no source, with `no-store` and `no-referrer`. The vendor's redirect is cross-site by nature, so the route
does not refuse cross-site navigations as the downloads route does: the state's binding is what makes it safe. The
pages turn `signin` and `reason` into fixed words and say nothing for a value they did not put there. S-08 offers the
sign-in to an OAuth source without a credential or in `needs_reauth`, and "Sign in again" in Settings.

## Consequences
- A stolen state is worth nothing without its owner's session, and a stolen code nothing without the app's secret,
  which only the worker opens; a replayed callback is refused before anything is sent.
- control-api holds no code, verifier or token past the request; Temporal's history holds boxes only.
- The callback stays a `GET` with the code in its query, as §11 has it: a code travels in an address by OAuth's
  design, is used once (the vendor's rule and the state's), and is worth nothing without the app's secret. The
  services keep uvicorn's access log and `httpx` at WARNING (`configure_logging`), so no service writes the address;
  an infrastructure access log that does finds a code already redeemed.
- A provider is a YAML file and two panel settings; a connector that signs in with it names it in its spec. More than
  sixty providers would reopen ADR-0004.
- With the simulator, `make dev` and CI sign in, sync and revoke without a vendor account or the internet; a cassette is
  the whole of what it answers, so a cursor query no cassette holds is 501 (seen as `vendor_error`).
- Isolation: both routes are tenant routes in `test_tenant_isolation.py` (A with B's source is 404; B's state, signed by
  this deployment, is `oauth-state-invalid` for A); `test_acquire_role.py` proves the worker's login reads the OAuth
  secrets and no other platform secret, and writes none.

## Correction to ADR-0116
ADR-0116 says the vendor simulator came with P4-T4b. It did not: it comes with P4-T5b2, where it is first needed, as
the mock authorisation server and the cassettes' server for `make dev`, CI and the demo.

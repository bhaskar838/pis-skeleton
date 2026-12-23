# ADR-0150: Phase 4's security sweep: every connector, every route
- Status: Accepted (P4-T12). Builds on ADR-0149 (the contract suite), ADR-0117 (the egress guard), ADR-0122 (the OAuth
  broker), ADR-0127 (webhooks), ADR-0118 (credentials)
- Date: 2026-12-23
- Spec references: §13 (Phase 4's security tests), §14; Phase 4 plan P4-T12

## Context
Phase 4 made DCS reach out: owners' credentials and tokens, addresses they type, vendors calling in. Each feature was
tested where it was built; the plan asks for the threats to be held across all of it: OAuth state tampering, replay
and cross-tenant callbacks; SSRF through owner-typed hosts and redirects; webhook forgery; no secret in any response
or log; every new route isolated.

## Decision
Three sweeps run over everything, so a connector or route added later is held too:

1. **The contract suite's security cases** (ADR-0149, every connector with its own config):
   * `hostile_hosts`: each text setting, and the account address a sign-in answers (`BASE_FROM`), set to loopback, the
     cloud metadata address, private ranges, `file://`, IPv4 in hex or decimal, a `user@` address: the connector's
     address refuses it or stays https at a host that is no such literal. It found that Odoo and WooCommerce took
     `https://127.0.0.1` and `https://user@host` as an owner's address; both now go through the SDK's
     `addresses.typed_address` (https, a public host, no user part, query or fragment).
   * `no_secret_logged`: nothing logged at production levels (INFO; dlt's logger at WARNING) while the suite runs
     holds a credential's value.
   * `webhooks`: a body signed with another secret, changed after signing or unsigned never verifies.
2. **No secret in a response** (`tests/security/test_api_responses.py`): every schema a 2xx response of control-api
   or data-api can hold, walked through the generated OpenAPI files; a property named like a secret must be a
   boolean, a count or a time, unless listed with its reason (Google Picker's public browser key; a webhook signing
   secret shown once).
3. **Every route isolated**: `tests/isolation` already fails on a control-api or data-api route not classified, and
   attacks each tenant route with another tenant's IDs (P4's routes: sources, OAuth, hooks, catalog, acquisition
   plan, drives).

What each threat rests on:

| Threat | Held by |
|---|---|
| OAuth state tampered, replayed, expired, borrowed by another organisation or person, a deleted source's | `control_api/tests/test_oauth.py` (signed, single-use, bound states; refusals before anything is sent) |
| SSRF: an owner-typed host | the suite's `hostile_hosts` (the connector), `acquire_worker/tests/test_egress.py` (every resolved address public, IPv4 forms in IPv6 too, no proxies) |
| SSRF: a redirect | `test_egress.py`'s `test_each_redirect_is_checked_again` (every hop checked again) |
| Webhook forgery and replay | the suite's `webhooks`, `dcs_connector_sdk/tests/test_webhooks.py`, `acquire_worker/tests/test_activities.py` (forged events counted, never landed; a late or replayed event never overwrites a newer read) |
| A secret in a response | `test_api_responses.py`; `control_api/tests/test_api_sources.py` (no route returns a credential) |
| A secret in a log | the suite's `no_secret_logged`; `dcs_common`'s redaction tests; `test_api_sources.py` (the credential never in a log line) |
| A tenant reaching another's data | `tests/isolation` |

## Consequences
* A connector's address rules, its logging and its webhook checks are judged alike; a new connector inherits them.
* The response check reads the generated OpenAPI, so it sees a route as soon as `make codegen` does.
* A name that resolves to a private address passes the connector's check and is refused by the egress guard when the
  connection is made: the guard stays the boundary, the connector the first check.

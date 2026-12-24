# ADR-0166: Trusting a database's server, and letting DCS in
- Status: Accepted (P5-T2c). Carries out P5-Q8 and the plan's D4. Builds on ADR-0152 and ADR-0153 (the SDK's database
  layer, Postgres), ADR-0154 (database sources), ADR-0118 (a source's secret goes to the worker sealed), ADR-0011 (panel
  settings) and ADR-0148 (a listing crosses Temporal sealed). Changes ADR-0153 §1: Postgres takes a pinned certificate
  that signed itself
- Date: 2026-12-24
- Spec references: §5.6 (static egress addresses, TLS), §8.8 (SSRF, credential theft), §9 (S-04, M-02)

## Context
Two things stop an owner from connecting a database straight away. Their firewall lets in only the addresses they list,
and they have none to list for DCS. And their server's certificate comes from no public CA: Google Cloud SQL and Amazon
RDS sign with CAs of their own, and a server somebody set up themselves signs its own. The easy ways out, opening the port
to the world and not checking the certificate, are the ones an attacker waits for.

While building it, a third thing came up. Anyone who may change a source may change its host, and DCS would then sign in
there with the password it holds: a colleague could have it sent to a server of their own.

## Decision

### 1. DCS's addresses, per region
Four panel settings, `wheels.egress_addresses_<region>`, hold the public addresses the workers of each region connect
from. S-04 shows those of the organisation's own region, with a button that copies them.

- A new kind of setting, `networks`: public addresses, or ranges of at most /24 (IPv4) and /64 (IPv6), at most twenty,
  written one way. A private address or a provider's whole range is refused with the line it stands on.
- They are guarded: a staff admin's to change, as the key that signs tools is. An address listed here is let in to
  clients' databases.
- They are empty until the region has fixed addresses (NAT gateways with Elastic IPs, Phase 9). S-04 then says that DCS has
  none there, and that a database must not be opened to everyone for it.

The plan offered only SSH and the Bridge where a region has no fixed address. Neither exists for databases yet, and many
owners run no firewall by address, so a direct connection stays on offer. P5-T8c leads with SSH and the Bridge once they
are there.

### 2. What a server is trusted by
`source.config.tls`, beside the settings, so the Connector Spec does not change:

| Choice | Kept | The server is accepted when |
|---|---|---|
| public CAs (nothing kept) | – | a public CA signed its certificate, which names the host |
| the owner's CA | `{"mode": "ca", "certificate", "check_name": true}` | that CA signed it, and it names the host |
| a CA that signs this server alone | the same with `"check_name": false` | that CA signed it |
| one certificate, pinned | `{"mode": "pinned", "certificate"}` | it shows that certificate |

- **There is no choice without TLS and none that skips the check.** A connection in plain text is made only to a host the
  deployment names as its own (development and CI; staging and production refuse the setting), and later inside an SSH
  tunnel (P5-T2b).
- **The name goes unchecked only with one CA certificate.** Cloud SQL can give each instance a CA of its own, and its
  certificate names the host only with Private Service Connect, so its documentation has clients check the CA alone. With
  a CA that signs many servers,
  such as Amazon's for a region, any of them would pass for the owner's: a bundle always has its names checked.
- **What is kept is what was read.** At most 64 KiB and 40 certificates, each parsed and written again, so nothing pasted
  beside them is stored. A private key is refused, with words that say to keep it. So is a certificate that has expired,
  and as a CA one that signs nothing.
- The worker reads the same document and stops at one it does not understand. It never falls back to the public CAs.

**Postgres.** libpq cannot pin a certificate. One that signed itself, as the only root it trusts, comes to the same. A
pinned one that another CA signed fails (`tls_failed`), and the page says beforehand that it cannot be pinned
(`can_pin`). An engine whose driver can hold a server to any certificate says so in its connector (`PINS_ANY`).

### 3. Seeing the certificate before pinning it
`POST /v1/sources/{id}/certificate` (`sources:write`, audited by outcome) shows the certificate the server presents now:
who it is for, who signed it, its dates and its SHA-256, which the owner compares with their server's own. The worker goes
through the egress guard, speaks the engine's greeting, makes TLS and leaves. No user and no password is sent, and nothing
is trusted by looking. The certificate names the owner's hosts, so it crosses Temporal sealed with the tenant's key and is
not kept.

### 4. A credential is for the host it was typed for
Where the spec's `hosts` name an address the owner types (Postgres, Odoo, WooCommerce):

- **control-api** refuses a new host without the credential typed again (422). S-04 and S-08 ask for it as soon as the host
  differs. Another port, database name or certificate does not need it.
- **The acquire worker** is what makes it hold. The hosts are sealed with the credential, under the tenant's key, and
  compared with the source's at every check, look and sync. A credential given for another host is refused before
  anything is connected to, whether two edits crossed or the row was changed some other way.

A host is compared without regard to case, spaces or a last dot or slash. The vendor's own addresses, chosen by a
subdomain or a region, are the vendor's servers and are left alone, as are OAuth tokens, whose hosts the provider's file
names. A credential stored before this for such a source is refused until it is typed again: only development stacks hold
one, since DCS has no customers in production yet.

## Consequences
- The form for the choices of §2 comes with P5-T8c. Until then S-04 says a certificate of the owner's own cannot be used
  there, and the API takes one.
- An address removed from the panel is still open in clients' firewalls: DCS must keep an Elastic IP it has published, or
  tell the owners before it lets it go. Phase 9's runbook gets this.
- A pinned certificate that is replaced stops the source with `tls_failed`. That is what pinning is for.
- Changing what a server is trusted by does not make it another database: cursors stay.
- Each further engine brings its greeting (`before_tls`) and says whether it can pin.

## Alternatives considered
- **An "ignore certificate errors" switch:** somebody always turns it on, and DCS would be sending passwords to whoever
  answers.
- **Trusting the certificate a server shows the first time:** the first time is as good as any for an attacker, and the
  owner would never know there had been a question.
- **`tls` in each connector's `config_schema`:** a contract version for something every engine shares, and a certificate
  among the settings a form draws.
- **Only the API's rule for a new host:** two requests at the same moment can cross, and the worker is the one that holds
  the password.
- **One list of addresses for every region:** an owner in Mumbai would let in servers that never call them.

## Tests
- `control_api/tests/test_certificates.py`: certificates and addresses, accepted and refused.
  `test_database_sources.py`: the choices, the certificate shown, the credential typed again, the addresses per region.
- `connectors/postgres/tests/test_postgres.py`: the real libpq against stand-in servers for each choice;
  `test_postgres_db.py`: a Postgres that speaks TLS with a CA's, a self-signed and another certificate.
- `acquire_worker/tests`: the certificate file, a document it cannot read, the certificate sealed, and a credential refused
  for another host at a check and in a sync.

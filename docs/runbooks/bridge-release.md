# Runbook: a release of DCS Bridge

For who releases the agent. What is behind each step: ADR-0169 (releases and updates), ADR-0181 (downloads), ADR-0183
(installers).

## Once
- **The update key**: an ECDSA P-256 key in KMS (`ECC_NIST_P256`, `SIGN_VERIFY`). Its public half goes into
  `DCS_BRIDGE_UPDATE_KEYS` of control-api and of every build, as `<id>=<base64 of its DER>`. Make the next key a year
  before you need it, and build it into releases beside the first: an agent takes a release only by a key it has.
- **The certificate** for Windows programs in the store of the Windows computer that builds; its thumbprint is
  `DCS_BRIDGE_CERTIFICATE`. A timestamp server of its issuer goes into `DCS_BRIDGE_TIMESTAMP`: without one, installers
  stop being trusted on the day the certificate ends.
- **The OpenPGP key** for the Linux packages: `SIGNING_KEY` is its file, `NFPM_PASSPHRASE` its passphrase.
- **WiX's licence.** Its binaries are free for who earns less than US$10,000 a year with what they are used for. From
  then on DCS owes the Open Source Maintenance Fee: https://docs.firegiant.com/wix/osmf/. `build.ps1` accepts the
  licence for DCS, as the founder agreed on 2026-12-25.

## Each release
1. On a Linux with an x64 processor and on one with an arm64, from a clean checkout of the release's commit, with gcc:
   `bash scripts/go.sh odbc odbc/`. It is what reads ODBC data sources on Linux, and only such a computer builds it
   (ADR-0189). Put both files into one folder of the Windows computer.
2. On Windows, in Git Bash, from a clean checkout of the same commit:

       export DCS_BRIDGE_VERSION=1.2.0 DCS_BRIDGE_UPDATE_KEYS=2027-01=MFkw...
       export DCS_BRIDGE_CERTIFICATE=<thumbprint> DCS_BRIDGE_TIMESTAMP=<address>
       export DCS_BRIDGE_SIGN="pwsh -NoProfile -File $PWD/bridge_agent/packaging/windows/sign.ps1"
       export DCS_BRIDGE_ODBC=<the folder of step 1>
       bash scripts/go.sh agent dist/
       bash scripts/go.sh packages dist/ installers/
       pwsh bridge_agent/packaging/windows/build.ps1 -Version 1.2.0 -Programs dist -Out installers

   Every file is signed now. Whatever changes one of them from here on makes a new release necessary.
3. The manifest, signed by KMS, and the folder that is served:

       uv run python scripts/bridge_release.py make --version 1.2.0 --replaces-from 1.0.0 \
           --programs dist/ --installers installers/ --out release/ --key-id 2027-01 --kms <key ARN>

4. Put all of `release/` but `release.json` where `wheels.bridge_downloads_url` points. Nothing there is ever changed or
   deleted: an agent or a browser may ask for an older one.
5. Give `release.json` to DCS: M-06, or `POST /v1/admin/bridge/releases`. It is offered to nobody yet.
6. Raise it on M-06: 5%, a day, 25%, a day, 100%. Look at how many computers connect with it. S-07 offers a release's
   installers from 100% on.

## When it goes wrong
- **Computers do not come back with it**: pause it on M-06. An agent that does not connect goes back to the program
  before by itself, after a few tries.
- **It must not be used at all**: withdraw it. That is for good; release the next number.
- **The update key is lost or known to others**: withdraw what it signed, and release with the next key, which the
  agents already have.

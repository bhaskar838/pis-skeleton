# ADR-0181: Where DCS Bridge is downloaded
- Status: Accepted (P5-T6a1). Begins the plan's D8; the installers themselves are P5-T6a2. Builds on ADR-0169 (signed
  releases) and ADR-0164 (S-07)
- Date: 2026-12-25
- Spec references: §5.9 (installers), §9.2 (S-07), §9.3 (M-06); Phase 5 plan D8

## Context
A release of the Bridge Agent (ADR-0169) reaches a computer that already has one. A new computer begins with an
installer, which a person downloads. That person needs three answers from S-07: which file, from where, and whether what
arrived is what DCS made. And DCS must decide which release a new computer begins with, while a newer one is being tried
on a few.

The installers are built later (WiX, nfpm: software DCS does not have yet). What they need on DCS's side does not depend
on how they are built.

## Decision

### 1. The manifest names the installers
`ReleaseManifest` gains `installers`: each one's system, processor, name, SHA-256 and size. So one signature covers all
of a release, and staff cannot offer an installer that was not released with its program. The agent passes over them.

The contract (`dcs_contracts.bridge.releases.read`) refuses a name that is a path or an address, a name whose ending is
not its system's (`msi`: Windows; `deb`, `rpm`: Linux), an installer for a machine the release has no program for, and
two of one kind for one machine. A release without installers is allowed: it is for the computers that have the agent.

Version 1 of the protocol is in no release, so there is no new minor version (as with ADR-0169).

### 2. One folder is served
`scripts/bridge_release.py make --installers <folder>` takes files named `DCS-Bridge-<version>-<x64|arm64>.<kind>` and
refuses one of another version. What it writes is what the downloads address serves:

    <SHA-256>                a program: where an agent asks for it (ADR-0169)
    <SHA-256>/<name>         an installer: where S-07 links to, and the name the browser saves
    release.json             what staff hand to DCS (M-06); not for the public

Every name is made from the content, so a file is never replaced by another, a cache may keep it for ever, and a page
opened yesterday still finds its file. Any place that serves files over HTTPS will do: the object store behind a CDN in
production. The files are put there first, and the release is taken after.

The address is a panel setting, `wheels.bridge_downloads_url`, which only staff admins change: it decides where owners
fetch the program that reads their books. The agent's own address is built into it and does not follow the setting. An
address DCS could move would be one more thing to trust; a wrong file is refused either way.

### 3. Which release a new computer begins with
`GET /v1/bridge/installers` (`sources:read`) answers the newest release that is **active, offered to everyone (100%) and
has installers**. One that is still being tried on some computers is not what a new one begins with, and one that was
paused or withdrawn is no longer offered; the release before it is. The answer is the same for every organisation, and
it has no secret: an installer has no organisation in it. The pairing code says whose a computer is.

S-07 shows a button for each file, Windows' first, with its size, and each SHA-256 with how to compare it. While DCS
offers none, the page says to ask the DCS team, as before.

### 4. Builds
`scripts/go.sh agent` names the programs as the release script takes them, and sets a release's version, its update
keys, the relay and the downloads address from its environment. It refuses a version without keys: such an agent could
never take an update.

## Consequences
- P5-T6a2 has only to put files into one folder: WiX's MSI, nfpm's packages, signed.
- A first release must be offered to everyone before S-07 shows it, though no computer has the agent yet. M-06 says so
  beside the release.
- The three signatures have three readers: DCS's own on the manifest (the agent, and control-api when it takes a
  release), Authenticode on the MSI (Windows) and GPG on the packages (Linux). The SHA-256 on S-07 is for a person who
  wants to compare; it comes over the same TLS as the link, so it guards against a damaged download or a wrong file at
  the downloads address, not against someone who can change DCS's own page.
- DCS does not see who downloads.

## Alternatives considered
- **Links with a signature that expires, made for each owner**: the files have no secret, and IT departments keep a link
  and deploy from it.
- **control-api serves the files**: the API would carry 15 MB to every new computer, for nothing gained.
- **An installer per organisation, with the pairing code inside**: it would be a password in a Downloads folder, and
  each would need its own signature.
- **A public page listing every version**: only one is right for a new computer.

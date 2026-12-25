# ADR-0183: The installers of DCS Bridge
- Status: Accepted (P5-T6a3, P5-T6b). The last part of the plan's D8. Builds on ADR-0181 (where they are downloaded),
  ADR-0182 (what they ask of the agent) and ADR-0161 (the service)
- Date: 2026-12-25
- Spec references: §5.9 (installers), §13 P5-T6, §14; Phase 5 plan D8

## Context
A business installs DCS Bridge once, and an owner without an IT department must be able to: download a file, open it,
see the agent's page. A business that has an IT department deploys the same file by policy, without a window. On both
ways the service must run as an account that can do little, only the owner's choices may be readable, an update must
keep the pairing, and a removal must take the keys along.

## Decision

### 1. One MSI, one deb, one rpm
| File | For | Built with |
|---|---|---|
| `DCS-Bridge-<version>-x64.msi` | Windows 10 (1607), Windows Server 2016 and later | WiX 7 |
| `DCS-Bridge-<version>-<x64\|arm64>.deb` | Debian, Ubuntu | nfpm |
| `DCS-Bridge-<version>-<x64\|arm64>.rpm` | Red Hat, Fedora, SUSE | nfpm |

No organisation is in them: the pairing code says whose a computer is. The oldest Windows is what Go still supports; the
MSI says so instead of leaving a service that does not start.

nfpm is pinned beside the other Go tools (`packages/go/tools`). WiX is pinned in `packaging/windows/.config`, and runs
on Windows only. The licence of its binaries asks a maintenance fee of businesses that earn US$10,000 a year or more.
The founder accepted it for DCS on 2026-12-25 (docs/runbooks/bridge-release.md).

### 2. What the MSI does
1. The program and its notices to `C:\Program Files\DCS Bridge`, which only administrators write to, and that folder on
   the `PATH`.
2. The service `DCSBridge`: started with the machine, a little later than the rest, started again 30 seconds after it
   ends with an error, as `NT SERVICE\DCSBridge`, the account Windows makes with it.
3. `dcs-bridge prepare` (ADR-0182), then the service starts. With `PAIRING_CODE` the command runs once more with the
   code, without a word to the installer's log: a log is what people send to each other.
4. *DCS Bridge* in the Start menu: the agent's page. The last window offers to open it.

The windows are WiX's own, without a licence to accept or a folder to choose: welcome, install, done.

**An update puts the new version in place before the old one goes** (`afterInstallExecute`). The usual way is the other
round: the old service is deleted, and one of the same name made. Whether Windows gives an account that was deleted its
old DPAPI keys is nowhere written, and without them the agent's vault does not open and the computer has to be paired
again. So the service is changed, never deleted, while the program stays.

**A removal** stops the service, runs `dcs-bridge wipe` and takes the rest. When `wipe` fails the removal goes on: a
program that cannot be removed is the worse of the two, and the keys open only for the service's account, which goes
too. A first install that fails takes back what `prepare` made.

### 3. What the Linux packages do
The program in `/usr/bin`, the unit (ADR-0161 §7), an empty `/etc/dcs-bridge`, an account `dcs-bridge` without a login.
The service starts at once and with the machine, and the package says how to pair. An update restarts a service that
runs, and leaves off one that an administrator turned off. A removal stops it and runs `wipe`; when that fails, so does
the removal, and the administrator reads why. The account stays, as is usual there.

There is no script for after a removal: with one, dpkg keeps the package's name in mind, and takes the next install for
an update.

### 4. Signatures
- **The Windows programs and the MSI** carry an Authenticode signature (`packaging/windows/sign.ps1`), checked right
  after it is made. The 32-bit helper is signed before the agent takes it in, so it is signed when the agent writes it
  out: a computer that runs signed programs only runs it too.
- **The deb and the rpm** are signed with OpenPGP.
- **The release's manifest** (ADR-0169) is made after these, so its hashes are those of the signed files.

CI makes a certificate and keys for each run and has its own computer trust them. The production certificate is the
founder's to buy (P5-Q1); until then Windows says that it does not know the publisher.

### 5. The licences of what is inside
Every program that ships has other people's code in it, and their licences ask to be passed on. `scripts/go.sh agent`
writes `NOTICES-<system>.txt` from the modules that are really in the program, and the installers put it beside the
program.

### 6. A build that could not start is no build
The agent's build ends by asking the program it made for its version. A program whose update keys cannot be read would
refuse to start on every computer, with no agent there to take a better release: `version` refuses then too, and the
build with it.

### 7. One test, from installing to removing
`bridge_agent/internal/installed` (build tag `installed`) needs a computer of its own. It installs a release, has it
pair with a relay it runs itself, has DCS ask a simulated Tally for its companies, puts the next release over it, and
removes it. Between those it looks: the service's account and how it starts, who may read the folders, that nothing
listens but the page on 127.0.0.1, that the pairing code is not in the installer's log, that the updated agent is still
the same agent with the same resources, and that nothing is left but the administrator's own files.

`scripts/ci/bridge_installers.sh` builds two releases and runs it: in CI on Windows and Ubuntu for every push, and by
hand on the build server for Linux on ARM.

## What the test found
- `dcs-bridge pair` typed right after installing made the page's key itself, as root; the agent could then not read it,
  and its page stayed shut. The command line now waits for the agent (15 seconds at most) and never makes a file.

## Consequences
- An owner needs an administrator's yes to install, once.
- The MSI is for 64-bit Intel and AMD. Windows on ARM runs it by emulation.
- Building an MSI needs a Windows computer: CI's, until releases have one of their own (Phase 9).

## Alternatives considered
- **An EXE installer (Inno Setup, NSIS):** friendlier windows, but IT departments deploy MSI by policy.
- **MSIX:** Windows takes only signed ones, so nothing could be tried before the certificate is there, and its services
  run as three fixed accounts only.
- **A repository for apt and dnf:** the agent updates itself (ADR-0169), so a repository would be a second way for one
  thing.
- **LocalSystem for the service:** no installer has trouble with it, and neither has anybody who finds a hole in the
  agent.
- **A window in the installer that asks for the pairing code:** the agent's page does, and there a wrong code can be
  typed again.

# ADR-0182: What installing and removing asks of the agent
- Status: Accepted (P5-T6a2). The second part of the plan's D8; the packages are P5-T6a3. Builds on ADR-0161 (the
  agent's folders, its page, a silent install's code) and ADR-0169 (updates)
- Date: 2026-12-25
- Spec references: §5.9 (installers, keys removed on uninstall), §10 (secrets); Phase 5 plan D8

## Context
An installer copies files and registers a service. Three things around that only the agent can do right: who may read
and write its folders, how the person who installed it gets to its page, and what must be gone when it is removed.

Looking at the first one found a gap. On Windows the agent's folder is `C:\ProgramData\DCS Bridge`, and **every user of
a Windows computer may make folders and files in `C:\ProgramData`**. The agent already refused a *data* folder of
another account (ADR-0161). It did not look at `agent.json`, which names the relay. Any user of the computer could have
made that file before the agent was installed, and a new agent would have called a relay of theirs: its TLS certificate
would have been a good one, and the pairing code would have gone there. No agent is installed anywhere yet.

## Decision

### 1. What the agent believes was written by an administrator
`internal/access` is one answer to "whose is this": a file or folder is trusted when the system, the machine's
administrators or the agent's own account owns it, for an owner can always write, whatever the access list says.

- `agent.json` of another owner is refused, by name and with who wrote it. The question is asked of the file that is
  open, not of its path, so it cannot be exchanged in between.
- Of a link the owner is who made the link. Any user may make a folder that leads to one of the system's, and that one's
  owner would have been trusted.
- On Linux nothing changes: `/etc/dcs-bridge` is root's, and the package makes it.

### 2. `dcs-bridge prepare`, for the installer
The MSI runs it once, as the system, after the service is registered and before it starts:

    dcs-bridge.exe prepare "<SID of who installs>" "<pairing code of a silent install>"

- It makes the agent's folders with their access lists from the first moment: `C:\ProgramData\DCS Bridge` for the
  administrators to write and the service to read, `data` and `logs` for the service. The service runs as
  `NT SERVICE\DCSBridge`, an account Windows makes with the service and for which there is no password.
- A folder that another account made there is **moved aside**, to `DCS Bridge.not-ours-<time>`, never deleted and never
  used: it may be somebody's, and whoever made it could write there again. The installer's log says so, and what to do if
  it was the administrator's own: with User Account Control off (as on GitHub's machines, which showed it), what an
  administrator writes belongs to them and not to the group.
- A silent install's code goes where the agent looks for it, once (ADR-0161 §6).
- It writes `DCS Bridge.url`, a link to the agent's page with the page's key in it, for the Start menu. Only the
  administrators and the account that installed can read it. Until now an owner needed an administrator's command line
  to see their own page.

Doing it again changes nothing, so a repair is the same command. What comes in is checked before anything is written: a
code has a code's shape, and the account is a SID written out, for in an access list Windows takes a word of two letters
as one of its own groups.

It is not in the program's usage text: nobody calls it by hand.

### 3. `dcs-bridge wipe`, for removing
Uninstalling stops the service and runs it. It deletes the keys first, so that what an interrupted removal leaves behind
opens for nobody, then the spool, the settings, the releases it had taken, the logs and the link, and then the folders
that are empty.

- It goes by the agent's own file names. An administrator may have set `data_dir` to a folder that has other things in
  it, and those are not ours to delete.
- `agent.json` stays: the administrator wrote it, it has no secret, and a new install wants it again.
- It refuses while an agent answers on its page: one that runs would only make new keys.
- An update is not a removal: the packages run it only when the program goes for good.

A person may run it too, before a computer is sold for example; it is in the usage text.

DCS is not told. The program is gone by the time anything could be said, and a computer that is thrown away says nothing
either. What ends a computer's access is *Remove* on S-07, which takes effect at once (ADR-0159). Until then its
certificate lies nowhere any more, and it is `offline` there, with a message after a day.

## Alternatives considered
- **The MSI makes the folders and their lists** (WiX's `PermissionEx`): the installer would then have to know what the
  agent keeps and where `agent.json` says it does, and the folder somebody else made is a case it cannot express.
- **Deleting the whole folder on removal:** `data_dir` may be any folder.
- **`agent.json` in `C:\Program Files`:** only administrators write there, which is what is needed; but an update or a
  removal of the program would take it along, and Windows' own rule is that data does not lie beside programs.
- **Refusing a folder of another account instead of moving it:** then any user of the computer could keep the agent from
  being installed, and the administrator would have to find out why.
- **Opening the page after installing without a link:** the page needs its key, and the installer's window is not the
  user's browser.

## Consequences
- An administrator who works with an ordinary account and types the administrator's password when Windows asks: who
  "installs" is then the administrator's account, and the link is that one's. The owner's page is still one command away
  (`dcs-bridge page`).
- P5-T6a3's packages have three things to do: copy, register, and run these two commands.

## Tests
- `bridge_agent/internal/install`: the lists on every folder read back from Windows; the service can take the code; the
  link is the installing account's; a repair; bad input stops before anything is written; `Wipe` leaves an
  administrator's other files. A folder and an `agent.json` of another account, and a link's owner, need an
  administrator to set up, and run on CI's Windows runner.
- `tests/bridge/test_agent.py`: the real program refuses to wipe while it runs, and after a computer's whole life, from
  its code to its removal, leaves `agent.json` alone. A new file the agent keeps and `Wipe` does not know fails it.

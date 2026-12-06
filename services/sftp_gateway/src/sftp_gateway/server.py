"""The SSH server and each session's virtual drop folder (ADR-0037).

**Login.** Public keys only: no passwords, no keyboard-interactive, no host-based or GSS logins. The user name is the
organisation's slug; control-api says whether the offered key is one of that organisation's active keys
(``/internal/sftp/login``, no side effects). A connection gets ``MAX_AUTH_ATTEMPTS`` distinct keys before it is
closed, ``LOGIN_TIMEOUT_S`` to finish logging in, and no shell, exec, SCP, port, agent or X11 forwarding.

**The folder.** Nothing in it maps to a disk: every request is answered from this session's memory, so no path can
reach the gateway's own files. It only receives files:

* ``open`` for writing asks control-api for an upload (``/internal/sftp/open``, which applies the panel limits) and
  streams the writes to its staging key (:class:`~sftp_gateway.writer.StagingWriter`);
* ``close`` stores the file and hands it to ingest (``/internal/sftp/received``): the reply to ``close`` comes once
  the workflow is queued, so a client that saw its transfer succeed knows the file was taken;
* a file closed under a temporary name (WinSCP's ``*.filepart``, rclone's ``*.partial``) waits for the client's
  ``rename`` and is handed over under the final name; if it is removed instead, or the session ends first, the
  upload is cancelled;
* a session that ends while a file is still open (the connection dropped, the client was killed) abandons it: asyncssh
  closes such files itself, after the channel is already closing, so they are never taken as complete;
* listings show the folders made and the files sent in this session only; folders are kept for the session, files
  are named by their last path segment;
* reading, deleting received files, links and locks are refused; ``setstat`` and ``fsync`` are accepted and ignored.
"""

from __future__ import annotations

import logging
import posixpath
import re
import stat
import time
import uuid
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import Any, NoReturn

import asyncssh
from asyncssh import SFTPAttrs, SFTPName
from asyncssh.constants import (
    FILEXFER_TYPE_DIRECTORY,
    FILEXFER_TYPE_REGULAR,
    FXF_APPEND,
    FXF_EXCL,
    FXF_READ,
    FXF_WRITE,
)

from sftp_gateway.control import ControlClient, ControlRefusedError, ControlUnavailableError, Opened
from sftp_gateway.store import Staging, StoreUnavailableError
from sftp_gateway.writer import TOO_LARGE, StagingWriter, WriteRefusedError

log = logging.getLogger(__name__)

MAX_AUTH_ATTEMPTS = 10
LOGIN_TIMEOUT_S = 30
KEEPALIVE_S = 60
MAX_ENTRIES = 10_000  # folders and files one session keeps in its listing
# SHA-1 signatures (ssh-rsa) are not accepted; RSA keys sign with SHA-2.
SIGNATURE_ALGS = (
    "ssh-ed25519",
    "ecdsa-sha2-nistp256",
    "ecdsa-sha2-nistp384",
    "ecdsa-sha2-nistp521",
    "rsa-sha2-512",
    "rsa-sha2-256",
)
_TEMPORARY = re.compile(r"\.(filepart|partial)$", re.IGNORECASE)

# Why an upload was not taken, as control-api records it (``cancelled``: the client removed it).
INTERRUPTED = "transfer-interrupted"
STORE_FAILED = "transfer-failed"
NOT_RENAMED = "transfer-not-renamed"
REMOVED = "cancelled"

_REFUSALS: dict[str, Callable[[str], asyncssh.SFTPError]] = {
    "key-revoked": asyncssh.SFTPPermissionDenied,
    "org-not-active": asyncssh.SFTPPermissionDenied,
    "consent-required": asyncssh.SFTPPermissionDenied,
    "not-found": asyncssh.SFTPPermissionDenied,
}
_MESSAGES = {
    "key-revoked": "This key can no longer send files.",
    "org-not-active": "Your organisation is not ready to receive files.",
    "consent-required": "An owner of your organisation must accept the data processing agreement first.",
    "not-found": "This key can no longer send files.",
    "too-many-uploads": "Too many files are being sent at once. Wait for one to finish.",
    "too-many-files": "Too many files were sent in the last hour. Try again later.",
    "invalid-filename": "That file name cannot be used.",
    TOO_LARGE: "The file is larger than the upload limit.",
    "transfer-out-of-order": "Writes must follow each other: the file was not taken.",
}
UNAVAILABLE = "The service is unavailable. Try again in a few minutes."


@dataclass
class Gateway:
    """What every connection of one process shares: control-api, the staging bucket, and its capacity."""

    control: ControlClient
    staging: Staging
    max_connections: int = 200
    max_open_files: int = 64
    part_bytes: int | None = None  # None: sized from each file's limit (tests use small parts)
    connections: int = 0
    open_files: int = 0


def vpath(raw: bytes | str) -> str:
    """A request path in the virtual folder: absolute, normalised, never above ``/``."""
    text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else raw
    return posixpath.normpath("/" + text.lstrip("/"))


def is_temporary(path: str) -> bool:
    return _TEMPORARY.search(posixpath.basename(path)) is not None


def _refuse(slug: str) -> NoReturn:
    raise _REFUSALS.get(slug, asyncssh.SFTPFailure)(_MESSAGES.get(slug, "The file was refused."))


# ----------------------------------------------------------------------------------------------- login
class Gate(asyncssh.SSHServer):
    """One connection: who may log in, and which key did."""

    def __init__(self, gateway: Gateway) -> None:
        self.gateway = gateway
        self.username: str | None = None
        self.key_id: uuid.UUID | None = None
        self._conn: asyncssh.SSHServerConnection | None = None
        self._counted = False
        self._checked: dict[tuple[str, str], uuid.UUID | None] = {}
        self._candidate: tuple[str, uuid.UUID] | None = None

    def connection_made(self, conn: asyncssh.SSHServerConnection) -> None:
        self._conn = conn
        if self.gateway.connections >= self.gateway.max_connections:
            log.warning("sftp connection refused: the gateway is full")
            conn.close()
            return
        self.gateway.connections += 1
        self._counted = True

    def connection_lost(self, exc: Exception | None) -> None:
        if self._counted:
            self.gateway.connections -= 1
            self._counted = False

    def begin_auth(self, username: str) -> bool:
        return True

    def password_auth_supported(self) -> bool:
        return False

    def kbdint_auth_supported(self) -> bool:
        return False

    def host_based_auth_supported(self) -> bool:
        return False

    def public_key_auth_supported(self) -> bool:
        return True

    async def validate_public_key(self, username: str, key: asyncssh.SSHKey) -> bool:
        """asyncssh asks for each key offered and again for the signed request; the signature is checked after a
        True answer. The key of the last True answer is the one that logged in when ``auth_completed`` follows."""
        self._candidate = None
        asked = (username, key.get_fingerprint("sha256"))
        if asked not in self._checked:
            if len(self._checked) >= MAX_AUTH_ATTEMPTS:
                log.warning("sftp connection closed: too many keys offered")
                if self._conn is not None:
                    self._conn.close()
                return False
            try:
                self._checked[asked] = await self.gateway.control.login(*asked)
            except (ControlUnavailableError, ControlRefusedError) as exc:
                log.warning("sftp login check failed", extra={"error": str(exc)})
                return False
        key_id = self._checked[asked]
        if key_id is None:
            return False
        self._candidate = (username, key_id)
        return True

    def auth_completed(self) -> None:
        if self._candidate is not None:
            self.username, self.key_id = self._candidate
            log.info("sftp login", extra={"key_id": str(self.key_id)})


# ---------------------------------------------------------------------------------------------- folder
@dataclass
class _Entry:
    size: int
    mtime: int


@dataclass(eq=False)
class Transfer:
    """An open (or closed, temporary-named) file of this session."""

    path: str
    opened: Opened
    writer: StagingWriter
    failed: str | None = None
    closed: bool = False


class DropFolder(asyncssh.SFTPServer):
    """One SFTP session's write-only virtual folder. Every ``SFTPServer`` method is overridden: asyncssh's own
    implementations work on the local disk."""

    def __init__(self, chan: asyncssh.SSHServerChannel[bytes], gateway: Gateway) -> None:
        super().__init__(chan)
        owner = chan.get_connection().get_owner()
        if (
            not isinstance(owner, Gate) or owner.key_id is None
        ):  # pragma: no cover - asyncssh authenticates first
            raise asyncssh.SFTPPermissionDenied("Not logged in")
        self.gateway = gateway
        self.key_id: uuid.UUID = owner.key_id
        self._started = int(time.time())
        self._dirs: set[str] = {"/"}
        self._files: dict[str, _Entry] = {}
        self._held: dict[str, Transfer] = {}

    # -- names and attributes
    def _dir_attrs(self) -> SFTPAttrs:
        return SFTPAttrs(
            type=FILEXFER_TYPE_DIRECTORY,
            permissions=stat.S_IFDIR | 0o755,
            uid=0,
            gid=0,
            atime=self._started,
            mtime=self._started,
        )

    def _file_attrs(self, entry: _Entry) -> SFTPAttrs:
        return SFTPAttrs(
            type=FILEXFER_TYPE_REGULAR,
            permissions=stat.S_IFREG | 0o644,
            size=entry.size,
            uid=0,
            gid=0,
            atime=entry.mtime,
            mtime=entry.mtime,
        )

    def _attrs(self, path: str) -> SFTPAttrs:
        if path in self._dirs:
            return self._dir_attrs()
        entry = self._files.get(path)
        if entry is None:
            raise asyncssh.SFTPNoSuchFile("No such file")
        return self._file_attrs(entry)

    def _room(self) -> None:
        if len(self._dirs) + len(self._files) >= MAX_ENTRIES:
            raise asyncssh.SFTPFailure("Too many files in one session. Connect again to send more.")

    def _parent_exists(self, path: str) -> None:
        if posixpath.dirname(path) not in self._dirs:
            raise asyncssh.SFTPNoSuchFile("No such folder")

    def format_user(self, uid: int | None) -> str:
        return "dcs"

    def format_group(self, gid: int | None) -> str:
        return "dcs"

    def format_longname(self, name: SFTPName) -> None:
        super().format_longname(name)  # "ls -l" text from the attributes only

    def map_path(self, path: bytes) -> bytes:
        return vpath(path).encode()

    def reverse_map_path(self, path: bytes) -> bytes:
        return vpath(path).encode()

    def realpath(self, path: bytes) -> bytes:
        return vpath(path).encode()

    def stat(self, path: bytes) -> SFTPAttrs:
        return self._attrs(vpath(path))

    def lstat(self, path: bytes) -> SFTPAttrs:
        return self._attrs(vpath(path))

    async def scandir(self, path: bytes) -> AsyncIterator[SFTPName]:
        folder = vpath(path)
        if folder not in self._dirs:
            raise asyncssh.SFTPNoSuchFile("No such folder")
        yield SFTPName(filename=b".", attrs=self._dir_attrs())
        yield SFTPName(filename=b"..", attrs=self._dir_attrs())
        for child in sorted(
            p for p in (*self._dirs, *self._files) if p != "/" and posixpath.dirname(p) == folder
        ):
            yield SFTPName(filename=posixpath.basename(child).encode(), attrs=self._attrs(child))

    def setstat(self, path: bytes, attrs: SFTPAttrs) -> None:
        self._attrs(vpath(path))  # times and modes are not kept: accepted for clients that always set them

    def lsetstat(self, path: bytes, attrs: SFTPAttrs) -> None:
        self._attrs(vpath(path))

    def mkdir(self, path: bytes, attrs: SFTPAttrs) -> None:
        folder = vpath(path)
        if folder in self._dirs or folder in self._files:
            raise asyncssh.SFTPFileAlreadyExists("Already exists")
        self._parent_exists(folder)
        self._room()
        self._dirs.add(folder)

    def rmdir(self, path: bytes) -> None:
        folder = vpath(path)
        if folder == "/" or folder not in self._dirs:
            raise asyncssh.SFTPNoSuchFile("No such folder")
        if any(p != folder and posixpath.dirname(p) == folder for p in (*self._dirs, *self._files)):
            raise asyncssh.SFTPFailure("The folder is not empty")
        self._dirs.discard(folder)

    # -- writing files
    async def open(self, path: bytes, pflags: int, attrs: SFTPAttrs) -> Transfer:
        if pflags & FXF_READ or not pflags & FXF_WRITE:
            raise asyncssh.SFTPPermissionDenied("Files cannot be read back from this folder.")
        if pflags & FXF_APPEND:
            raise asyncssh.SFTPPermissionDenied("Appending is not supported: send the whole file.")
        target = vpath(path)
        if target in self._dirs:
            raise asyncssh.SFTPFailure("That is a folder")
        self._parent_exists(target)
        if pflags & FXF_EXCL and target in self._files:
            raise asyncssh.SFTPFileAlreadyExists("Already exists")
        if target not in self._files:
            self._room()
        if self.gateway.open_files >= self.gateway.max_open_files:
            raise asyncssh.SFTPFailure("The server is busy. Try again in a moment.")
        try:
            opened = await self.gateway.control.open(self.key_id, posixpath.basename(target))
        except ControlRefusedError as exc:
            _refuse(exc.slug)
        except ControlUnavailableError:
            raise asyncssh.SFTPFailure(UNAVAILABLE) from None
        self.gateway.open_files += 1
        self._files[target] = _Entry(0, int(time.time()))
        writer = StagingWriter(
            self.gateway.staging, opened.staging_key, opened.max_bytes, part_bytes=self.gateway.part_bytes
        )
        return Transfer(target, opened, writer)

    def open56(
        self, path: bytes, desired_access: int, flags: int, attrs: SFTPAttrs
    ) -> NoReturn:  # pragma: no cover - the server speaks SFTP version 3 only
        raise asyncssh.SFTPOpUnsupported("SFTP version 3 only")

    async def write(self, file_obj: object, offset: int, data: bytes) -> int:
        transfer = self._transfer(file_obj)
        if transfer.failed is not None:
            raise asyncssh.SFTPFailure(_MESSAGES.get(transfer.failed, "The file was not taken."))
        try:
            await transfer.writer.write(offset, data)
        except WriteRefusedError as exc:
            transfer.failed = exc.code
            raise asyncssh.SFTPFailure(_MESSAGES[exc.code]) from None
        except StoreUnavailableError:
            transfer.failed = STORE_FAILED
            raise asyncssh.SFTPFailure(UNAVAILABLE) from None
        entry = self._files.get(transfer.path)
        if entry is not None:
            entry.size = transfer.writer.size
        return len(data)

    async def close(self, file_obj: object) -> None:
        transfer = self._transfer(file_obj)
        if transfer.closed:
            return
        transfer.closed = True
        self.gateway.open_files -= 1
        if self.channel.is_closing():
            # The session is ending with this file still open: asyncssh closes it on the way out.
            await self._drop(transfer, transfer.failed or INTERRUPTED)
            return
        if transfer.failed is not None:
            await self._drop(transfer, transfer.failed)
            raise asyncssh.SFTPFailure(_MESSAGES.get(transfer.failed, "The file was not taken."))
        try:
            size = await transfer.writer.finish()
        except WriteRefusedError as exc:
            await self._drop(transfer, exc.code)
            raise asyncssh.SFTPFailure(_MESSAGES[exc.code]) from None
        except StoreUnavailableError:
            await self._drop(transfer, STORE_FAILED)
            raise asyncssh.SFTPFailure(UNAVAILABLE) from None
        self._files[transfer.path] = _Entry(size, int(time.time()))
        if is_temporary(transfer.path):
            self._held[transfer.path] = transfer  # the client renames it next
            return
        await self._hand_over(transfer, None)

    async def _hand_over(self, transfer: Transfer, filename: str | None) -> None:
        try:
            await self.gateway.control.received(
                self.key_id, transfer.opened.upload_id, transfer.writer.size, filename
            )
        except ControlRefusedError as exc:
            self._files.pop(transfer.path, None)
            _refuse(exc.slug)
        except ControlUnavailableError:
            # Stored but not handed over: the upload stays "uploading" until the stale-upload sweeper expires it.
            self._files.pop(transfer.path, None)
            raise asyncssh.SFTPFailure("The file could not be handed over. Send it again.") from None
        log.info("sftp file received", extra={"upload_id": str(transfer.opened.upload_id)})

    async def _drop(self, transfer: Transfer, reason: str) -> None:
        """Forget a file that will not be ingested: discard its bytes and tell control-api why (best effort)."""
        self._files.pop(transfer.path, None)
        try:
            if transfer.writer.finished:
                await self.gateway.staging.delete(transfer.opened.staging_key)
            else:
                await transfer.writer.abort()
        except StoreUnavailableError:
            log.warning("sftp staging cleanup failed", extra={"upload_id": str(transfer.opened.upload_id)})
        try:
            await self.gateway.control.cancel(self.key_id, transfer.opened.upload_id, reason)
        except (ControlRefusedError, ControlUnavailableError):
            log.warning("sftp cancel not recorded", extra={"upload_id": str(transfer.opened.upload_id)})

    def _transfer(self, file_obj: object) -> Transfer:
        if not isinstance(
            file_obj, Transfer
        ):  # pragma: no cover - asyncssh only hands back what open returned
            raise asyncssh.SFTPInvalidHandle("Invalid handle")
        return file_obj

    def fstat(self, file_obj: object) -> SFTPAttrs:
        transfer = self._transfer(file_obj)
        return self._file_attrs(
            _Entry(transfer.writer.size, self._files.get(transfer.path, _Entry(0, 0)).mtime)
        )

    def fsetstat(self, file_obj: object, attrs: SFTPAttrs) -> None:
        self._transfer(file_obj)

    def fsync(self, file_obj: object) -> None:
        self._transfer(file_obj)  # the file is stored when it is closed

    # -- renaming and removing
    async def rename(self, oldpath: bytes, newpath: bytes) -> None:
        old, new = vpath(oldpath), vpath(newpath)
        transfer = self._held.get(old)
        if transfer is None:
            if old in self._files:
                raise asyncssh.SFTPPermissionDenied("Files that were received cannot be renamed.")
            raise asyncssh.SFTPNoSuchFile("No such file")
        if new in self._dirs:
            raise asyncssh.SFTPFailure("That is a folder")
        self._parent_exists(new)
        del self._held[old]
        entry = self._files.pop(old)
        transfer.path = new
        self._files[new] = entry
        await self._hand_over(transfer, posixpath.basename(new))

    async def posix_rename(self, oldpath: bytes, newpath: bytes) -> None:
        await self.rename(oldpath, newpath)

    async def remove(self, path: bytes) -> None:
        target = vpath(path)
        transfer = self._held.pop(target, None)
        if transfer is not None:
            await self._drop(transfer, REMOVED)
            return
        if target in self._files:
            raise asyncssh.SFTPPermissionDenied("Files that were received cannot be deleted.")
        raise asyncssh.SFTPNoSuchFile("No such file")

    async def exit(self) -> None:
        """The session ended: temporary files never renamed are not ingested."""
        held, self._held = self._held, {}
        for transfer in held.values():
            await self._drop(transfer, NOT_RENAMED)

    # -- refused
    def read(self, file_obj: object, offset: int, size: int) -> NoReturn:
        raise asyncssh.SFTPPermissionDenied("Files cannot be read back from this folder.")

    def readlink(self, path: bytes) -> NoReturn:
        raise asyncssh.SFTPNoSuchFile("No such link")

    def symlink(self, oldpath: bytes, newpath: bytes) -> NoReturn:
        raise asyncssh.SFTPPermissionDenied("Links are not supported.")

    def link(self, oldpath: bytes, newpath: bytes) -> NoReturn:
        raise asyncssh.SFTPPermissionDenied("Links are not supported.")

    def lock(self, file_obj: object, offset: int, length: int, flags: int) -> NoReturn:
        raise asyncssh.SFTPOpUnsupported("Locks are not supported.")

    def unlock(self, file_obj: object, offset: int, length: int) -> NoReturn:
        raise asyncssh.SFTPOpUnsupported("Locks are not supported.")

    def statvfs(self, path: bytes) -> NoReturn:
        raise asyncssh.SFTPOpUnsupported("Not supported.")

    def fstatvfs(self, file_obj: object) -> NoReturn:
        raise asyncssh.SFTPOpUnsupported("Not supported.")


# ---------------------------------------------------------------------------------------------- server
def server_options(host_keys: list[asyncssh.SSHKey]) -> dict[str, Any]:
    """The listener's options: SFTP only, keys only, nothing forwarded, no configuration files read."""
    return {
        "server_host_keys": host_keys,
        "config": None,
        "public_key_auth": True,
        "password_auth": False,
        "kbdint_auth": False,
        "host_based_auth": False,
        "gss_host": None,
        "signature_algs": list(SIGNATURE_ALGS),
        "login_timeout": LOGIN_TIMEOUT_S,
        "keepalive_interval": KEEPALIVE_S,
        "keepalive_count_max": 3,
        "allow_pty": False,
        "agent_forwarding": False,
        "allow_scp": False,
        "rdns_lookup": False,
        "sftp_version": 3,
    }


async def listen(
    gateway: Gateway, host: str, port: int, host_keys: list[asyncssh.SSHKey]
) -> asyncssh.SSHAcceptor:
    return await asyncssh.listen(
        host,
        port,
        server_factory=lambda: Gate(gateway),
        sftp_factory=lambda chan: DropFolder(chan, gateway),
        **server_options(host_keys),
    )

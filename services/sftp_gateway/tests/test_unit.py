"""SFTP gateway (P1-T9b, ADR-0037) without Docker: the staging writer, the virtual drop folder, logins, and a real
SSH client against the server on a loopback port (control-api and the object store faked)."""

from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import asyncssh
import httpx
import pytest
from asyncssh.constants import FXF_APPEND, FXF_CREAT, FXF_EXCL, FXF_READ, FXF_TRUNC, FXF_WRITE

from sftp_gateway import writer as writer_mod
from sftp_gateway.__main__ import load_host_key, serve
from sftp_gateway.control import ControlClient, ControlRefusedError, ControlUnavailableError, Opened
from sftp_gateway.server import (
    INTERRUPTED,
    MAX_AUTH_ATTEMPTS,
    NOT_RENAMED,
    REMOVED,
    DropFolder,
    Gate,
    Gateway,
    Transfer,
    is_temporary,
    listen,
    vpath,
)
from sftp_gateway.settings import SftpGatewaySettings
from sftp_gateway.store import StoreUnavailableError
from sftp_gateway.writer import MIB, OUT_OF_ORDER, TOO_LARGE, StagingWriter, WriteRefusedError, part_size

WRITE = FXF_WRITE | FXF_CREAT | FXF_TRUNC
KEY_ID = uuid.UUID("0190f0f0-0000-7000-8000-000000000001")


# ------------------------------------------------------------------------------------------- fakes
class FakeStaging:
    """The staging bucket in memory: objects, and multipart uploads that become objects when completed."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.multipart: dict[str, tuple[str, list[bytes]]] = {}
        self.aborted: list[str] = []
        self.fail: str | None = None  # name of the method that fails

    def _check(self, method: str) -> None:
        if self.fail == method:
            raise StoreUnavailableError(method)

    async def put(self, key: str, data: bytes) -> None:
        self._check("put")
        self.objects[key] = data

    async def start(self, key: str) -> str:
        self._check("start")
        upload_id = f"mp-{len(self.multipart) + 1}"
        self.multipart[upload_id] = (key, [])
        return upload_id

    async def part(self, key: str, upload_id: str, number: int, data: bytes) -> str:
        self._check("part")
        parts = self.multipart[upload_id][1]
        assert number == len(parts) + 1
        parts.append(data)
        return f"etag-{number}"

    async def complete(self, key: str, upload_id: str, etags: list[str]) -> None:
        self._check("complete")
        _key, parts = self.multipart.pop(upload_id)
        assert etags == [f"etag-{n}" for n in range(1, len(parts) + 1)]
        self.objects[key] = b"".join(parts)

    async def abort(self, key: str, upload_id: str) -> None:
        self._check("abort")
        self.multipart.pop(upload_id)
        self.aborted.append(upload_id)

    async def delete(self, key: str) -> None:
        self._check("delete")
        self.objects.pop(key, None)


class FakeControl:
    """control-api's decisions, scripted."""

    def __init__(self) -> None:
        self.keys: dict[tuple[str, str], uuid.UUID] = {}
        self.logins: list[tuple[str, str]] = []
        self.opened: list[tuple[uuid.UUID, str, Opened]] = []
        self.received_calls: list[tuple[uuid.UUID, uuid.UUID, int, str | None]] = []
        self.cancels: list[tuple[uuid.UUID, uuid.UUID, str]] = []
        self.max_bytes = 1024
        self.refuse_open: Exception | None = None
        self.refuse_received: Exception | None = None
        self.refuse_login: Exception | None = None
        self.refuse_cancel: Exception | None = None

    async def login(self, username: str, fingerprint: str) -> uuid.UUID | None:
        self.logins.append((username, fingerprint))
        if self.refuse_login is not None:
            raise self.refuse_login
        return self.keys.get((username, fingerprint))

    async def open(self, key_id: uuid.UUID, filename: str) -> Opened:
        if self.refuse_open is not None:
            raise self.refuse_open
        upload_id = uuid.uuid4()
        opened = Opened(upload_id, f"staging/sftp/{upload_id}-x", self.max_bytes)
        self.opened.append((key_id, filename, opened))
        return opened

    async def received(
        self, key_id: uuid.UUID, upload_id: uuid.UUID, size: int, filename: str | None = None
    ) -> bool:
        if self.refuse_received is not None:
            raise self.refuse_received
        self.received_calls.append((key_id, upload_id, size, filename))
        return True

    async def cancel(self, key_id: uuid.UUID, upload_id: uuid.UUID, reason: str) -> None:
        if self.refuse_cancel is not None:
            raise self.refuse_cancel
        self.cancels.append((key_id, upload_id, reason))


class FakeConn:
    def __init__(self, owner: Any = None) -> None:
        self.owner = owner
        self.closed = False

    def get_owner(self) -> Any:
        return self.owner

    def close(self) -> None:
        self.closed = True


class FakeChan:
    def __init__(self, owner: Gate) -> None:
        self.conn = FakeConn(owner)
        self.closing = False

    def get_connection(self) -> FakeConn:
        return self.conn

    def is_closing(self) -> bool:
        return self.closing


def make_gateway(**kwargs: Any) -> tuple[Gateway, FakeControl, FakeStaging]:
    control, staging = FakeControl(), FakeStaging()
    gateway = Gateway(control, staging, **kwargs)  # type: ignore[arg-type]
    return gateway, control, staging


def make_folder(**kwargs: Any) -> tuple[DropFolder, FakeChan, FakeControl, FakeStaging, Gateway]:
    gateway, control, staging = make_gateway(**kwargs)
    gate = Gate(gateway)
    gate.key_id = KEY_ID
    chan = FakeChan(gate)
    return DropFolder(chan, gateway), chan, control, staging, gateway  # type: ignore[arg-type]


async def send(folder: DropFolder, path: str, data: bytes) -> Transfer:
    handle = await folder.open(path.encode(), WRITE, asyncssh.SFTPAttrs())
    await folder.write(handle, 0, data)
    await folder.close(handle)
    return handle


async def names(folder: DropFolder, path: str) -> list[str]:
    return [n.filename.decode() async for n in folder.scandir(path.encode())]  # type: ignore[union-attr]


# ------------------------------------------------------------------------------------------ writer
async def test_a_small_file_becomes_one_object() -> None:
    staging = FakeStaging()
    w = StagingWriter(staging, "k", 100, part_bytes=8)  # type: ignore[arg-type]
    await w.write(0, b"abc")
    await w.write(3, b"de")
    assert await w.finish() == 5
    assert staging.objects == {"k": b"abcde"} and not staging.multipart


async def test_a_large_file_is_streamed_in_parts() -> None:
    staging = FakeStaging()
    w = StagingWriter(staging, "k", 100, part_bytes=5)  # type: ignore[arg-type]
    for i in range(0, 12, 3):
        await w.write(i, bytes(range(i, i + 3)))
    assert [len(p) for p in staging.multipart["mp-1"][1]] == [5, 5]  # two full parts sent while writing
    assert await w.finish() == 12
    assert staging.objects["k"] == bytes(range(12))


async def test_writes_ahead_of_a_gap_wait_for_it() -> None:
    staging = FakeStaging()
    w = StagingWriter(staging, "k", 100, part_bytes=50)  # type: ignore[arg-type]
    await w.write(4, b"efgh")
    await w.write(8, b"ij")
    assert w.size == 0
    await w.write(0, b"abcd")
    assert w.size == 10
    await w.finish()
    assert staging.objects["k"] == b"abcdefghij"


async def test_a_gap_never_filled_refuses_the_file() -> None:
    w = StagingWriter(FakeStaging(), "k", 100)  # type: ignore[arg-type]
    await w.write(4, b"x")
    with pytest.raises(WriteRefusedError) as err:
        await w.finish()
    assert err.value.code == OUT_OF_ORDER


async def test_rewriting_or_repeating_bytes_is_refused() -> None:
    w = StagingWriter(FakeStaging(), "k", 100)  # type: ignore[arg-type]
    await w.write(0, b"abc")
    with pytest.raises(WriteRefusedError):
        await w.write(1, b"z")
    await w.write(10, b"x")
    with pytest.raises(WriteRefusedError):
        await w.write(10, b"x")


async def test_too_much_data_ahead_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(writer_mod, "MAX_AHEAD", 4)
    w = StagingWriter(FakeStaging(), "k", 100)  # type: ignore[arg-type]
    await w.write(10, b"abc")
    with pytest.raises(WriteRefusedError):
        await w.write(20, b"de")


async def test_writing_past_the_limit_is_refused() -> None:
    w = StagingWriter(FakeStaging(), "k", 10)  # type: ignore[arg-type]
    await w.write(0, b"x" * 10)
    with pytest.raises(WriteRefusedError) as err:
        await w.write(10, b"y")
    assert err.value.code == TOO_LARGE


async def test_abort_drops_an_unfinished_multipart_upload() -> None:
    staging = FakeStaging()
    w = StagingWriter(staging, "k", 100, part_bytes=2)  # type: ignore[arg-type]
    await w.write(0, b"abcde")
    await w.abort()
    assert staging.aborted == ["mp-1"] and not staging.objects
    await w.abort()  # nothing left to drop
    small = StagingWriter(staging, "s", 100)  # type: ignore[arg-type]
    await small.write(0, b"a")
    await small.abort()
    assert staging.aborted == ["mp-1"]


def test_parts_fit_the_largest_file_in_s3s_part_limit() -> None:
    assert part_size(20 * 1024 * MIB) == 8 * MIB
    assert part_size(100 * 1024 * MIB) == 12 * MIB
    assert part_size(100 * 1024 * MIB) * writer_mod.MAX_PARTS >= 100 * 1024 * MIB


# ------------------------------------------------------------------------------------------ folder
def test_paths_never_leave_the_virtual_root() -> None:
    assert vpath(b".") == "/"
    assert vpath(b"../../etc/passwd") == "/etc/passwd"
    assert vpath(b"//a/./b/../c") == "/a/c"
    assert vpath("in/x.csv") == "/in/x.csv"
    assert is_temporary("/a/x.csv.filepart") and is_temporary("x.csv.1a2b3c.partial")
    assert not is_temporary("/a/filepart.csv")


def test_every_sftp_server_method_is_overridden() -> None:
    """asyncssh's own SFTPServer methods read and write the local disk: none may be inherited."""
    helpers = {"convert_attrs"}  # converts the attributes our methods return; touches nothing
    inherited = [
        name
        for name, member in vars(asyncssh.SFTPServer).items()
        if callable(member)
        and not name.startswith("_")
        and name not in helpers
        and name not in vars(DropFolder)
    ]
    assert inherited == []


async def test_a_file_is_stored_and_handed_to_ingest_on_close() -> None:
    folder, _chan, control, staging, gateway = make_folder()
    assert folder.realpath(b".") == b"/"
    await send(folder, "/march.csv", b"item,amount\n")
    [(key_id, filename, opened)] = control.opened
    assert key_id == KEY_ID and filename == "march.csv"
    assert staging.objects[opened.staging_key] == b"item,amount\n"
    assert control.received_calls == [(KEY_ID, opened.upload_id, 12, None)]
    assert folder.stat(b"/march.csv").size == 12
    assert await names(folder, "/") == [".", "..", "march.csv"]
    assert gateway.open_files == 0


async def test_a_temporary_name_waits_for_the_rename() -> None:
    folder, _chan, control, _staging, _gw = make_folder()
    await send(folder, "/x.csv.filepart", b"a,b\n")
    assert control.received_calls == []
    await folder.rename(b"/x.csv.filepart", b"/x.csv")
    [(_k, upload_id, size, filename)] = control.received_calls
    assert (size, filename) == (4, "x.csv") and upload_id == control.opened[0][2].upload_id
    assert await names(folder, "/") == [".", "..", "x.csv"]
    with pytest.raises(asyncssh.SFTPPermissionDenied):
        await folder.rename(b"/x.csv", b"/y.csv")  # handed over: no more renames


async def test_a_removed_temporary_file_is_cancelled() -> None:
    folder, _chan, control, staging, _gw = make_folder()
    await send(folder, "/x.csv.filepart", b"a,b\n")
    await folder.remove(b"/x.csv.filepart")
    opened = control.opened[0][2]
    assert control.cancels == [(KEY_ID, opened.upload_id, REMOVED)]
    assert opened.staging_key not in staging.objects and control.received_calls == []


async def test_temporary_files_never_renamed_are_cancelled_when_the_session_ends() -> None:
    folder, _chan, control, staging, _gw = make_folder()
    await send(folder, "/a.partial", b"1")
    await folder.exit()
    assert [c[2] for c in control.cancels] == [NOT_RENAMED] and not staging.objects


async def test_a_file_still_open_when_the_connection_drops_is_abandoned() -> None:
    folder, chan, control, staging, gateway = make_folder(part_bytes=2)
    handle = await folder.open(b"/big.csv", WRITE, asyncssh.SFTPAttrs())
    await folder.write(handle, 0, b"abcdef")
    chan.closing = True  # asyncssh closes open files after the channel is closing
    await folder.close(handle)
    await folder.close(handle)  # a second close changes nothing
    assert [c[2] for c in control.cancels] == [INTERRUPTED]
    assert staging.aborted == ["mp-1"] and control.received_calls == []
    assert gateway.open_files == 0 and await names(folder, "/") == [".", ".."]


async def test_a_file_over_the_limit_is_refused_and_cancelled() -> None:
    folder, _chan, control, _staging, _gw = make_folder()
    control.max_bytes = 4
    handle = await folder.open(b"/x", WRITE, asyncssh.SFTPAttrs())
    with pytest.raises(asyncssh.SFTPFailure, match="larger than the upload limit"):
        await folder.write(handle, 0, b"12345")
    with pytest.raises(asyncssh.SFTPFailure):
        await folder.write(handle, 5, b"6")  # the transfer stays failed
    with pytest.raises(asyncssh.SFTPFailure):
        await folder.close(handle)
    assert [c[2] for c in control.cancels] == [TOO_LARGE]


async def test_a_gap_at_close_or_a_store_failure_refuses_the_file() -> None:
    folder, _chan, control, staging, _gw = make_folder()
    handle = await folder.open(b"/gap", WRITE, asyncssh.SFTPAttrs())
    await folder.write(handle, 3, b"x")
    with pytest.raises(asyncssh.SFTPFailure, match="Writes must follow"):
        await folder.close(handle)
    staging.fail = "put"
    handle = await folder.open(b"/s", WRITE, asyncssh.SFTPAttrs())
    await folder.write(handle, 0, b"x")
    with pytest.raises(asyncssh.SFTPFailure, match="unavailable"):
        await folder.close(handle)
    folder2, _c, control2, staging2, _g = make_folder(part_bytes=1)
    staging2.fail = "part"
    handle = await folder2.open(b"/p", WRITE, asyncssh.SFTPAttrs())
    with pytest.raises(asyncssh.SFTPFailure, match="unavailable"):
        await folder2.write(handle, 0, b"xy")
    with pytest.raises(asyncssh.SFTPFailure):
        await folder2.close(handle)
    assert [c[2] for c in control.cancels] == [OUT_OF_ORDER, "transfer-failed"]
    assert [c[2] for c in control2.cancels] == ["transfer-failed"]


async def test_cleanup_failures_are_only_logged() -> None:
    folder, chan, control, staging, _gw = make_folder(part_bytes=1)
    handle = await folder.open(b"/x", WRITE, asyncssh.SFTPAttrs())
    await folder.write(handle, 0, b"ab")
    staging.fail, control.refuse_cancel = "abort", ControlUnavailableError("down")
    chan.closing = True
    await folder.close(handle)  # never raises on the way out


async def test_open_refusals_reach_the_client() -> None:
    folder, _chan, control, _staging, gateway = make_folder()
    attrs = asyncssh.SFTPAttrs()
    with pytest.raises(asyncssh.SFTPPermissionDenied):
        await folder.open(b"/x", FXF_READ, attrs)
    with pytest.raises(asyncssh.SFTPPermissionDenied):
        await folder.open(b"/x", FXF_READ | FXF_WRITE, attrs)
    with pytest.raises(asyncssh.SFTPPermissionDenied):
        await folder.open(b"/x", FXF_WRITE | FXF_APPEND, attrs)
    with pytest.raises(asyncssh.SFTPNoSuchFile):
        await folder.open(b"/missing/x", WRITE, attrs)
    with pytest.raises(asyncssh.SFTPFailure):
        await folder.open(b"/", WRITE, attrs)
    control.refuse_open = ControlRefusedError(429, "too-many-uploads")
    with pytest.raises(asyncssh.SFTPFailure, match="Too many files are being sent"):
        await folder.open(b"/x", WRITE, attrs)
    control.refuse_open = ControlRefusedError(409, "key-revoked")
    with pytest.raises(asyncssh.SFTPPermissionDenied, match="no longer send"):
        await folder.open(b"/x", WRITE, attrs)
    control.refuse_open = ControlRefusedError(409, "consent-required")  # ADR-0038
    with pytest.raises(asyncssh.SFTPPermissionDenied, match="data processing agreement"):
        await folder.open(b"/x", WRITE, attrs)
    control.refuse_open = ControlRefusedError(409, "something-new")
    with pytest.raises(asyncssh.SFTPFailure, match="refused"):
        await folder.open(b"/x", WRITE, attrs)
    control.refuse_open = ControlUnavailableError("down")
    with pytest.raises(asyncssh.SFTPFailure, match="unavailable"):
        await folder.open(b"/x", WRITE, attrs)
    assert gateway.open_files == 0


async def test_exclusive_create_and_capacity() -> None:
    folder, _chan, _control, _staging, gateway = make_folder(max_open_files=1)
    await send(folder, "/a", b"1")
    with pytest.raises(asyncssh.SFTPFileAlreadyExists):
        await folder.open(b"/a", WRITE | FXF_EXCL, asyncssh.SFTPAttrs())
    handle = await folder.open(b"/b", WRITE, asyncssh.SFTPAttrs())
    with pytest.raises(asyncssh.SFTPFailure, match="busy"):
        await folder.open(b"/c", WRITE, asyncssh.SFTPAttrs())
    assert folder.fstat(handle).size == 0
    folder.fsetstat(handle, asyncssh.SFTPAttrs())
    folder.fsync(handle)
    await folder.close(handle)
    assert gateway.open_files == 0


async def test_hand_over_failures_reach_the_client() -> None:
    folder, _chan, control, _staging, _gw = make_folder()
    control.refuse_received = ControlRefusedError(409, "key-revoked")
    with pytest.raises(asyncssh.SFTPPermissionDenied):
        await send(folder, "/a", b"1")
    control.refuse_received = ControlUnavailableError("down")
    with pytest.raises(asyncssh.SFTPFailure, match="handed over"):
        await send(folder, "/b", b"1")
    assert await names(folder, "/") == [".", ".."]


async def test_folders_live_for_the_session() -> None:
    folder, _chan, _control, _staging, _gw = make_folder()
    folder.mkdir(b"/exports", asyncssh.SFTPAttrs())
    with pytest.raises(asyncssh.SFTPFileAlreadyExists):
        folder.mkdir(b"/exports", asyncssh.SFTPAttrs())
    with pytest.raises(asyncssh.SFTPNoSuchFile):
        folder.mkdir(b"/no/such", asyncssh.SFTPAttrs())
    await send(folder, "/exports/a.csv", b"1")
    assert folder.lstat(b"/exports").permissions is not None
    assert await names(folder, "/") == [".", "..", "exports"]
    assert await names(folder, "/exports") == [".", "..", "a.csv"]
    with pytest.raises(asyncssh.SFTPNoSuchFile):
        await names(folder, "/nope")
    with pytest.raises(asyncssh.SFTPFailure, match="not empty"):
        folder.rmdir(b"/exports")
    folder.mkdir(b"/empty", asyncssh.SFTPAttrs())
    folder.rmdir(b"/empty")
    with pytest.raises(asyncssh.SFTPNoSuchFile):
        folder.rmdir(b"/")
    folder.setstat(b"/exports/a.csv", asyncssh.SFTPAttrs())
    folder.lsetstat(b"/exports", asyncssh.SFTPAttrs())
    with pytest.raises(asyncssh.SFTPNoSuchFile):
        folder.setstat(b"/missing", asyncssh.SFTPAttrs())
    assert folder.map_path(b"a/../b") == folder.reverse_map_path(b"/b") == b"/b"
    name = asyncssh.SFTPName(filename=b"a.csv", attrs=folder.stat(b"/exports/a.csv"))
    folder.format_longname(name)
    assert b"dcs" in name.longname and name.longname.endswith(b"a.csv")  # type: ignore[union-attr]


async def test_reading_deleting_and_linking_are_refused() -> None:
    folder, _chan, _control, _staging, _gw = make_folder()
    handle = await send(folder, "/a.csv", b"1")
    with pytest.raises(asyncssh.SFTPPermissionDenied):
        folder.read(handle, 0, 1)
    with pytest.raises(asyncssh.SFTPPermissionDenied):
        await folder.remove(b"/a.csv")
    with pytest.raises(asyncssh.SFTPNoSuchFile):
        await folder.remove(b"/missing")
    with pytest.raises(asyncssh.SFTPNoSuchFile):
        await folder.rename(b"/missing", b"/x")
    with pytest.raises(asyncssh.SFTPNoSuchFile):
        folder.stat(b"/missing")
    with pytest.raises(asyncssh.SFTPNoSuchFile):
        folder.readlink(b"/a.csv")
    for call in (
        lambda: folder.symlink(b"/a", b"/b"),
        lambda: folder.link(b"/a", b"/b"),
    ):
        with pytest.raises(asyncssh.SFTPPermissionDenied):
            call()
    for call in (
        lambda: folder.lock(handle, 0, 1, 0),
        lambda: folder.unlock(handle, 0, 1),
        lambda: folder.statvfs(b"/"),
        lambda: folder.fstatvfs(handle),
    ):
        with pytest.raises(asyncssh.SFTPOpUnsupported):
            call()
    assert folder.format_user(0) == folder.format_group(0) == "dcs"


async def test_renaming_a_temporary_file_onto_a_folder_or_nowhere_is_refused() -> None:
    folder, _chan, control, _staging, _gw = make_folder()
    folder.mkdir(b"/d", asyncssh.SFTPAttrs())
    await send(folder, "/x.filepart", b"1")
    with pytest.raises(asyncssh.SFTPFailure, match="folder"):
        await folder.rename(b"/x.filepart", b"/d")
    with pytest.raises(asyncssh.SFTPNoSuchFile):
        await folder.rename(b"/x.filepart", b"/no/x")
    await folder.posix_rename(b"/x.filepart", b"/d/x")
    assert control.received_calls[0][3] == "x"


async def test_one_session_keeps_a_bounded_listing(monkeypatch: pytest.MonkeyPatch) -> None:
    from sftp_gateway import server

    monkeypatch.setattr(server, "MAX_ENTRIES", 3)
    folder, _chan, _control, _staging, _gw = make_folder()
    folder.mkdir(b"/a", asyncssh.SFTPAttrs())
    await send(folder, "/b", b"1")
    with pytest.raises(asyncssh.SFTPFailure, match="Too many files"):
        folder.mkdir(b"/c", asyncssh.SFTPAttrs())
    with pytest.raises(asyncssh.SFTPFailure, match="Too many files"):
        await folder.open(b"/d", WRITE, asyncssh.SFTPAttrs())
    await send(folder, "/b", b"2")  # sending a name again needs no room


# -------------------------------------------------------------------------------------------- login
def public_key() -> asyncssh.SSHKey:
    return asyncssh.generate_private_key("ssh-ed25519").convert_to_public()


async def test_only_registered_keys_log_in_and_answers_are_cached() -> None:
    gateway, control, _staging = make_gateway()
    gate, conn = Gate(gateway), FakeConn()
    gate.connection_made(conn)  # type: ignore[arg-type]
    good, bad = public_key(), public_key()
    control.keys[("acme", good.get_fingerprint("sha256"))] = KEY_ID
    assert gate.begin_auth("acme") is True
    assert gate.public_key_auth_supported() is True
    assert not (
        gate.password_auth_supported() or gate.kbdint_auth_supported() or gate.host_based_auth_supported()
    )
    assert await gate.validate_public_key("acme", bad) is False
    assert await gate.validate_public_key("acme", good) is True  # the offer
    assert await gate.validate_public_key("acme", good) is True  # the signed request: not asked again
    assert len(control.logins) == 2
    gate.auth_completed()
    assert gate.key_id == KEY_ID and gate.username == "acme"
    gate.connection_lost(None)
    gate.connection_lost(None)
    assert gateway.connections == 0


async def test_too_many_keys_close_the_connection() -> None:
    gateway, control, _staging = make_gateway()
    gate, conn = Gate(gateway), FakeConn()
    gate.connection_made(conn)  # type: ignore[arg-type]
    for _ in range(MAX_AUTH_ATTEMPTS):
        assert await gate.validate_public_key("acme", public_key()) is False
    assert not conn.closed
    assert await gate.validate_public_key("acme", public_key()) is False
    assert conn.closed and len(control.logins) == MAX_AUTH_ATTEMPTS
    gate.auth_completed()
    assert gate.key_id is None


async def test_a_failed_login_check_is_not_cached() -> None:
    gateway, control, _staging = make_gateway()
    gate = Gate(gateway)
    key = public_key()
    control.refuse_login = ControlUnavailableError("down")
    assert await gate.validate_public_key("acme", key) is False
    control.refuse_login = None
    control.keys[("acme", key.get_fingerprint("sha256"))] = KEY_ID
    assert await gate.validate_public_key("acme", key) is True


def test_a_full_gateway_turns_connections_away() -> None:
    gateway, _control, _staging = make_gateway(max_connections=1)
    first, second = Gate(gateway), Gate(gateway)
    c1, c2 = FakeConn(), FakeConn()
    first.connection_made(c1)  # type: ignore[arg-type]
    second.connection_made(c2)  # type: ignore[arg-type]
    assert not c1.closed and c2.closed and gateway.connections == 1
    second.connection_lost(None)
    assert gateway.connections == 1


# --------------------------------------------------------------------------------- control client
async def test_the_control_client_speaks_the_internal_routes() -> None:
    seen: list[tuple[str, dict[str, Any], str | None]] = []
    upload_id = uuid.uuid4()

    def handler(request: httpx.Request) -> httpx.Response:
        import json

        body = json.loads(request.content)
        seen.append((request.url.path, body, request.headers.get("X-DCS-Hook-Key")))
        path = request.url.path
        if path.endswith("/login"):
            allowed = body["fingerprint"] == "SHA256:ok"
            return httpx.Response(200, json={"allowed": allowed, "key_id": str(KEY_ID) if allowed else None})
        if path.endswith("/open"):
            if body["filename"] == "busy":
                return httpx.Response(429, json={"type": "https://errors.dcs-pis.app/too-many-uploads"})
            if body["filename"] == "odd":
                return httpx.Response(400, content=b"not json")
            if body["filename"] == "boom":
                return httpx.Response(503)
            return httpx.Response(
                200, json={"upload_id": str(upload_id), "staging_key": "staging/sftp/x", "max_bytes": 10}
            )
        if path.endswith("/received"):
            return httpx.Response(200, json={"started": True})
        return httpx.Response(204)

    client = ControlClient(
        "http://control.test",
        "secret",
        client=httpx.AsyncClient(base_url="http://control.test", transport=httpx.MockTransport(handler)),
    )
    assert await client.login("acme", "SHA256:ok") == KEY_ID
    assert await client.login("acme", "SHA256:no") is None
    assert await client.open(KEY_ID, "a.csv") == Opened(upload_id, "staging/sftp/x", 10)
    with pytest.raises(ControlRefusedError) as err:
        await client.open(KEY_ID, "busy")
    assert err.value.slug == "too-many-uploads" and err.value.status == 429
    with pytest.raises(ControlRefusedError) as err:
        await client.open(KEY_ID, "odd")
    assert err.value.slug == "error"
    with pytest.raises(ControlUnavailableError):
        await client.open(KEY_ID, "boom")
    assert await client.received(KEY_ID, upload_id, 5, "b.csv") is True
    assert await client.received(KEY_ID, upload_id, 5) is True
    await client.cancel(KEY_ID, upload_id, REMOVED)
    assert {s[2] for s in seen} == {"secret"}
    assert seen[-3][1]["filename"] == "b.csv" and "filename" not in seen[-2][1]
    await client.aclose()


async def test_an_unreachable_control_api_is_unavailable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route")

    client = ControlClient(
        "http://control.test",
        "s",
        client=httpx.AsyncClient(base_url="http://control.test", transport=httpx.MockTransport(handler)),
    )
    with pytest.raises(ControlUnavailableError):
        await client.login("acme", "SHA256:x")


# ------------------------------------------------------------------------------------- entry point
async def test_the_gateway_needs_its_hook_key() -> None:
    with pytest.raises(SystemExit, match="DCS_SFTP_HOOK_SECRET"):
        await serve(SftpGatewaySettings(sftp_hook_secret=""))


def test_the_host_key_is_made_once_outside_production(tmp_path: Path) -> None:
    path = tmp_path / "keys" / "host"
    made = load_host_key(path, generate=True)
    again = load_host_key(path, generate=True)
    assert made.get_fingerprint() == again.get_fingerprint()
    if os.name == "posix":
        assert path.stat().st_mode & 0o777 == 0o600
    with pytest.raises(SystemExit, match="missing"):
        load_host_key(tmp_path / "absent", generate=False)


def test_two_processes_making_the_host_key_share_one(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "host"
    first = load_host_key(tmp_path / "other", generate=True)
    path.write_bytes(first.export_private_key())
    real_exists = Path.exists
    monkeypatch.setattr(Path, "exists", lambda self: False if self == path else real_exists(self))
    assert load_host_key(path, generate=True).get_fingerprint() == first.get_fingerprint()


# ------------------------------------------------------------------------- a real client, loopback
@pytest.fixture
async def live() -> AsyncIterator[tuple[int, FakeControl, FakeStaging, asyncssh.SSHKey]]:
    gateway, control, staging = make_gateway(part_bytes=4)
    host_key = asyncssh.generate_private_key("ssh-ed25519")
    client_key = asyncssh.generate_private_key("ssh-ed25519")
    control.keys[("acme", client_key.get_fingerprint("sha256"))] = KEY_ID
    server = await listen(gateway, "127.0.0.1", 0, [host_key])
    port = server.sockets[0].getsockname()[1]
    try:
        yield port, control, staging, client_key
    finally:
        server.close()
        await server.wait_closed()


def connect(port: int, key: asyncssh.SSHKey | None, **kwargs: Any) -> Any:
    return asyncssh.connect(
        "127.0.0.1",
        port,
        username=kwargs.pop("username", "acme"),
        client_keys=[key] if key is not None else None,
        known_hosts=None,
        agent_path=None,
        config=None,
        **kwargs,
    )


async def eventually(check: Any, timeout: float = 5.0) -> None:
    for _ in range(int(timeout / 0.05)):
        if check():
            return
        await asyncio.sleep(0.05)
    assert check()


async def test_a_client_sends_files_over_ssh(live: Any) -> None:
    port, control, staging, key = live
    async with connect(port, key) as conn, conn.start_sftp_client() as sftp:
        assert await sftp.realpath(".") == "/"
        async with sftp.open("march.csv", "wb") as f:
            await f.write(b"item,amount\nrent,1200.00\n")
        await sftp.mkdir("exports")
        async with sftp.open("exports/april.csv.filepart", "wb") as f:
            await f.write(b"a,b\n")
        await sftp.rename("exports/april.csv.filepart", "exports/april.csv")
        assert sorted(await sftp.listdir("/")) == [".", "..", "exports", "march.csv"]
        with pytest.raises(asyncssh.SFTPPermissionDenied):
            await sftp.open("march.csv", "rb")
        with pytest.raises(asyncssh.SFTPPermissionDenied):
            await sftp.remove("march.csv")
    assert [(r[2], r[3]) for r in control.received_calls] == [(25, None), (4, "april.csv")]
    first = control.opened[0][2]
    assert staging.objects[first.staging_key] == b"item,amount\nrent,1200.00\n"


async def test_no_shell_no_password_and_no_unknown_keys(live: Any) -> None:
    port, _control, _staging, key = live
    with pytest.raises(asyncssh.PermissionDenied):
        async with connect(port, asyncssh.generate_private_key("ssh-ed25519")):
            pass
    with pytest.raises(asyncssh.PermissionDenied):
        async with connect(port, None, password="guess"):
            pass
    with pytest.raises(asyncssh.PermissionDenied):
        async with connect(port, key, username="someone-else"):
            pass
    async with connect(port, key) as conn:
        with pytest.raises(asyncssh.ChannelOpenError):
            await conn.run("id", check=True)


async def test_a_dropped_connection_abandons_the_open_file(live: Any) -> None:
    port, control, staging, key = live
    conn = await connect(port, key)
    sftp = await conn.start_sftp_client()
    f = await sftp.open("big.csv", "wb")
    await f.write(b"0123456789")
    conn.abort()
    await eventually(lambda: bool(control.cancels))
    assert [c[2] for c in control.cancels] == [INTERRUPTED]
    assert control.received_calls == [] and not staging.objects and not staging.multipart


# ------------------------------------------------------------------------------------- object store
def test_the_store_writes_objects_and_multipart_uploads_to_s3() -> None:
    import boto3
    from moto import mock_aws

    from sftp_gateway.store import Staging, s3_client

    with mock_aws():
        s3 = boto3.client("s3", region_name="us-east-1")
        s3.create_bucket(Bucket="sftp-staging")
        staging = Staging(s3, "sftp-staging")

        async def scenario() -> None:
            await staging.put("staging/sftp/a", b"small")
            upload_id = await staging.start("staging/sftp/big")
            etags = [
                await staging.part("staging/sftp/big", upload_id, 1, b"x" * (5 * MIB)),
                await staging.part("staging/sftp/big", upload_id, 2, b"tail"),
            ]
            await staging.complete("staging/sftp/big", upload_id, etags)
            dropped = await staging.start("staging/sftp/dropped")
            await staging.abort("staging/sftp/dropped", dropped)
            await staging.delete("staging/sftp/a")
            with pytest.raises(StoreUnavailableError):
                await Staging(s3, "absent-bucket").put("staging/sftp/x", b"x")

        asyncio.run(scenario())
        assert s3.get_object(Bucket="sftp-staging", Key="staging/sftp/big")["ContentLength"] == 5 * MIB + 4
        assert "Contents" not in s3.list_objects_v2(Bucket="sftp-staging", Prefix="staging/sftp/a")
        assert not s3.list_multipart_uploads(Bucket="sftp-staging").get("Uploads")
        settings = SftpGatewaySettings(s3_endpoint=None, aws_region="us-east-1")
        assert s3_client(settings).meta.region_name == "us-east-1"

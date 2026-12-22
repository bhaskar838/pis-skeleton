"""Cloud drives (P4-T8a, ADR-0147): a connector whose source is files a person picked, not records.

A drive connector is a ``RestConnector`` with a valid Connector Spec v1 (an OAuth sign-in, no settings, one stream
``files``), so sign-in, token refresh, schedules and the source's pages work as for any
API source. Its sync is different: the acquire worker asks ``stat`` for each picked file's current version, fetches
the bytes of each file whose version changed (``download``, in chunks) and hands them to the file pipeline, which
parses them as it would an upload (SPEC §5.7 entry point 4). Nothing here reads a file's contents.

A pick is the ID the vendor's picker answered with, the name it showed and, for OneDrive and SharePoint, the drive
it lies in. Picks are not settings (Connector Spec v1's settings are typed values, not lists of objects): control-api
keeps them in the source's config beside its settings (``PUT /v1/sources/{id}/files``) and the acquire worker hands
them to the connector as ``files`` with the settings.

A version is whatever the vendor changes when the content changes (Drive's checksum or ``version``, Graph's ``cTag``,
Dropbox's ``content_hash``); DCS compares it, never interprets it.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from typing import Any, ClassVar

from dcs_connector_sdk.rest import ConnectorError, RestConnector
from dcs_connector_sdk.types import Event, ResolvedConfig, StreamSelection

FILES_SETTING = "files"
# the connectors whose sources keep picks
DRIVE_CONNECTORS = frozenset({"google_drive", "onedrive", "dropbox"})
# How an owner picks (ADR-0148): Google's Picker in the browser, since drive.file reaches only what is picked there;
# DCS's own listing for the others, whose sign-ins already read the owner's files, so no token reaches a browser.
PICKERS: Mapping[str, str] = {"google_drive": "google", "onedrive": "browse", "dropbox": "browse"}
STREAM = "files"
MAX_PICKS = 50
MAX_ENTRIES = 500  # a folder's entries one listing answers; past it, ``more``
CHUNK = 1 << 20  # bytes read from a download at a time
# the vendors' file and drive IDs; nothing that splits a path
PICK_ID = re.compile(r"[A-Za-z0-9!._:@\-]{1,200}")


class FileTooLargeError(ConnectorError):
    """A file larger than the deployment's upload limit: skipped, as an upload of it would be."""

    def __init__(self) -> None:
        super().__init__("file_too_large", stream=STREAM)


@dataclass(frozen=True)
class Pick:
    """One file a person picked: the vendor's ID, the name the picker showed and, where the vendor has drives, its
    drive."""

    id: str
    name: str
    drive_id: str | None = None


@dataclass(frozen=True)
class RemoteFile:
    """A picked file as the vendor describes it now. ``version`` changes when its content does; ``name`` is what the
    upload is called (a Google Sheet's gets ``.xlsx``, as it is exported)."""

    id: str
    name: str
    version: str
    size: int | None
    media_type: str | None
    drive_id: str | None = None


def picks_of(settings: Mapping[str, Any]) -> list[Pick]:
    """The ``files`` setting as picks; ``ValueError`` for anything a picker could not have answered."""
    raw = settings.get(FILES_SETTING)
    if not isinstance(raw, list) or not raw:
        raise ValueError("pick at least one file")
    if len(raw) > MAX_PICKS:
        raise ValueError(f"pick at most {MAX_PICKS} files")
    out: list[Pick] = []
    for item in raw:
        if not isinstance(item, Mapping):
            raise ValueError("a pick is an object")
        file_id, name, drive = item.get("id"), item.get("name"), item.get("drive_id")
        if not isinstance(file_id, str) or PICK_ID.fullmatch(file_id) is None:
            raise ValueError("a pick's id is the vendor's file ID")
        if not isinstance(name, str) or not 1 <= len(name) <= 255:
            raise ValueError("a pick's name has 1 to 255 characters")
        if drive is not None and (not isinstance(drive, str) or PICK_ID.fullmatch(drive) is None):
            raise ValueError("a pick's drive_id is the vendor's drive ID")
        out.append(Pick(file_id, name, drive))
    if len({(p.drive_id, p.id) for p in out}) != len(out):
        raise ValueError("a file is picked once")
    return out


@dataclass(frozen=True)
class Entry:
    """One item of a folder as DCS lists it for the owner to pick from: IDs, a name, a size; never contents."""

    id: str
    name: str
    folder: bool
    size: int | None = None
    drive_id: str | None = None


@dataclass(frozen=True)
class Listing:
    entries: list[Entry]
    more: bool = False  # the folder holds more than ``MAX_ENTRIES``


class DriveConnector(RestConnector):
    """Subclass, set ``id``, ``version``, ``BASE_URL`` and ``CHECK``, say how it signs in (``headers``), and answer
    ``stat`` and ``download_request`` for one file."""

    DRIVE: ClassVar[bool] = True
    START_SETTING = None
    STREAMS: ClassVar[Mapping[str, Any]] = {}  # nothing is read as records

    def auth(self, cfg: ResolvedConfig) -> None:
        return None

    def headers(self, cfg: ResolvedConfig) -> dict[str, str]:
        return {"Authorization": f"Bearer {cfg.credentials.get('access_token', '')}"}

    def settings_errors(self, cfg: ResolvedConfig) -> list[str]:
        typed = {k: v for k, v in cfg.settings.items() if k != FILES_SETTING}
        errors = super().settings_errors(ResolvedConfig(typed, cfg.auth_type, cfg.credentials, cfg.base_url))
        try:
            picks_of(cfg.settings)
        except ValueError as exc:
            errors.append(f"/settings/{FILES_SETTING}: {exc}")
        return errors

    def streams_named(self) -> tuple[str, ...]:
        return (STREAM,)

    def _url(self, cfg: ResolvedConfig, path: str) -> str:
        """A full address (another of its ``HOSTS``) as it is; a path at the connector's base, as for any."""
        if path.startswith("https://") or (cfg.base_url is not None and path.startswith(cfg.base_url)):
            return path
        return super()._url(cfg, path)

    def picks(self, cfg: ResolvedConfig) -> list[Pick]:
        try:
            return picks_of(cfg.settings)
        except ValueError:
            raise ConnectorError("invalid_settings", stream=STREAM) from None

    def stat(self, cfg: ResolvedConfig, pick: Pick) -> RemoteFile:
        """The file as the vendor describes it now; ``ConnectorError`` when it is gone or no longer shared."""
        raise NotImplementedError

    def download_request(self, cfg: ResolvedConfig, file: RemoteFile) -> tuple[str, str, Mapping[str, Any]]:
        """Where its bytes are fetched: ``(method, path, request keywords)`` for ``call``; a full address for another
        of the connector's ``HOSTS`` (Dropbox's content host), signed in the same way."""
        raise NotImplementedError

    def download(self, cfg: ResolvedConfig, file: RemoteFile, max_bytes: int) -> Iterator[bytes]:
        """The file's bytes in chunks; ``FileTooLargeError`` past ``max_bytes`` (declared or counted)."""
        if file.size is not None and file.size > max_bytes:
            raise FileTooLargeError
        method, path, kw = self.download_request(cfg, file)
        response = self.call(cfg, method, path, stream=True, **kw)
        try:
            seen = 0
            for chunk in response.iter_content(CHUNK):
                seen += len(chunk)
                if seen > max_bytes:
                    raise FileTooLargeError
                if chunk:
                    yield chunk
        finally:
            response.close()

    def browse(self, cfg: ResolvedConfig, folder: Pick | None) -> Listing:
        """A folder's files and folders (``None``: where the owner's files start), for DCS's own picker. A drive whose
        picks come from the vendor's picker in the browser (Google's) lists nothing."""
        raise ConnectorError("invalid_settings", stream=STREAM)

    def read(self, cfg: ResolvedConfig, streams: Any, state: Any) -> Iterator[Event]:
        """A drive is fetched (``stat``, ``download``), never read as records."""
        raise ConnectorError("invalid_settings", stream=STREAM)


def is_drive(cls: type[RestConnector]) -> bool:
    return bool(getattr(cls, "DRIVE", False))


__all__ = [
    "CHUNK",
    "DRIVE_CONNECTORS",
    "FILES_SETTING",
    "MAX_ENTRIES",
    "MAX_PICKS",
    "PICKERS",
    "STREAM",
    "DriveConnector",
    "Entry",
    "FileTooLargeError",
    "Listing",
    "Pick",
    "RemoteFile",
    "StreamSelection",
    "is_drive",
    "picks_of",
]

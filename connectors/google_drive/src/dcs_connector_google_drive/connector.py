"""Google Drive and Sheets (P4-T8a, ADR-0147): the files a person picked in Google Picker, fetched when they change.

What the connector relies on, from the Drive API v3 reference (the synthetic cassettes name it):

* **Signing in**: OAuth through the ``google`` provider with ``drive.file`` alone: the app reaches only the files the
  owner opened with it through Google Picker, nothing else in their Drive.
* **A file** (``GET /drive/v3/files/{id}``, ``fields`` naming what DCS reads, ``supportsAllDrives`` for shared
  drives): a stored file has ``md5Checksum`` (its content's) and ``size``; a Google Sheet has neither, only
  ``version``, which grows with every change on the server. The version DCS compares is the checksum when there is
  one, else ``version``.
* **Its bytes**: a stored file by ``?alt=media``; a Sheet exported as an Excel workbook (``/export`` with the xlsx
  media type), which Google allows up to 10 MB and refuses beyond with 403 ``exportSizeLimitExceeded``. Other Google
  documents (Docs, Slides) hold no table DCS reads and are refused.
* **Errors**: ``{"error": {"code", "message", "errors": [{"reason"}]}}``; 404 a file gone or no longer shared with the
  app, 403 ``rateLimitExceeded`` and ``userRateLimitExceeded`` are rate limits (read as 429). A check lists one file
  the app may see.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, ClassVar

import requests

from dcs_connector_sdk.drive import DriveConnector, Pick, RemoteFile
from dcs_connector_sdk.rest import ConnectorError
from dcs_connector_sdk.types import CheckReason, ResolvedConfig

SHEET = "application/vnd.google-apps.spreadsheet"
GOOGLE_NATIVE = "application/vnd.google-apps."
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
FIELDS = "id,name,mimeType,size,md5Checksum,version"
RATE_REASONS = frozenset({"rateLimitExceeded", "userRateLimitExceeded"})
SHEET_VERSION = "sheet-v"  # a Sheet's version as DCS keeps it: what it exports, not a stored file


def _reason(response: requests.Response) -> str | None:
    try:
        errors = response.json().get("error", {}).get("errors") or []
    except (ValueError, AttributeError):
        return None
    first = errors[0] if errors and isinstance(errors[0], Mapping) else {}
    reason = first.get("reason")
    return reason if isinstance(reason, str) else None


class GoogleDrive(DriveConnector):
    id = "google_drive"
    version = "1.0.0"
    BASE_URL = "https://www.googleapis.com"
    CHECK: ClassVar[tuple[str, Mapping[str, str]]] = (
        "/drive/v3/files",
        {"pageSize": "1", "fields": "files(id)"},
    )

    def answer_status(self, response: requests.Response) -> int:
        if response.status_code == 403 and _reason(response) in RATE_REASONS:
            return 429
        return response.status_code

    def reason_for(self, response: requests.Response) -> CheckReason:
        if response.status_code == 403 and _reason(response) == "exportSizeLimitExceeded":
            return "file_too_large"
        return super().reason_for(response)

    def stat(self, cfg: ResolvedConfig, pick: Pick) -> RemoteFile:
        body: Any = self.call(
            cfg,
            "GET",
            f"/drive/v3/files/{pick.id}",
            params={"fields": FIELDS, "supportsAllDrives": "true"},
        ).json()
        media = body.get("mimeType")
        if not isinstance(media, str) or (media.startswith(GOOGLE_NATIVE) and media != SHEET):
            raise ConnectorError("invalid_settings", stream="files")  # a Doc or a Slide: no table to read
        checksum, version = body.get("md5Checksum"), body.get("version")
        changed = checksum if isinstance(checksum, str) and checksum else version
        if not isinstance(changed, str | int) or str(changed) == "":
            raise ConnectorError("vendor_error", stream="files")
        name = str(body.get("name") or pick.name)
        size = body.get("size")
        if media == SHEET:
            workbook = name if name.lower().endswith(".xlsx") else f"{name}.xlsx"
            return RemoteFile(pick.id, workbook, f"{SHEET_VERSION}{changed}", None, XLSX)
        kept = f"md5:{changed}" if changed == checksum else f"v{changed}"
        return RemoteFile(pick.id, name, kept, int(size) if size else None, media)

    def download_request(self, cfg: ResolvedConfig, file: RemoteFile) -> tuple[str, str, Mapping[str, Any]]:
        if file.version.startswith(SHEET_VERSION):  # a Sheet, exported
            return "GET", f"/drive/v3/files/{file.id}/export", {"params": {"mimeType": XLSX}}
        return "GET", f"/drive/v3/files/{file.id}", {"params": {"alt": "media", "supportsAllDrives": "true"}}

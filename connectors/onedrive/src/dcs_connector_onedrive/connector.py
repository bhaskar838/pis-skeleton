"""OneDrive and SharePoint (P4-T8a, ADR-0147): the files a person picked in Microsoft's file picker, through Graph.

What the connector relies on, from the Microsoft Graph v1.0 reference (the synthetic cassettes name it):

* **Signing in**: OAuth through the ``microsoft`` provider (``Files.Read.All`` and ``offline_access``): any account,
  work, school or personal. The picker answers each file's item ID with its drive (``parentReference.driveId``), which
  OneDrive and every SharePoint library have; both are read the same way.
* **A file** (``GET /v1.0/drives/{drive}/items/{item}``, ``$select`` naming what DCS reads): ``cTag`` changes when its
  content does (``eTag`` also when its name or place does), so DCS compares ``cTag``; a folder (no ``file`` facet) is
  refused.
* **Its bytes** (``GET .../content``): 302 to a short-lived, pre-signed address on the tenant's SharePoint host or
  OneDrive's (``*.sharepoint.com``, ``*.1drv.com``, ``*.livefilestore.com``), which takes no sign-in (requests drops
  the header for another host).
* **Errors**: ``{"error": {"code", "message"}}``; 404 an item gone or no longer shared, 403 access denied, 429 and 503
  with ``Retry-After``. A check reads the signed-in person's drive ID.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, ClassVar

from dcs_connector_sdk.drive import DriveConnector, Pick, RemoteFile
from dcs_connector_sdk.rest import ConnectorError
from dcs_connector_sdk.types import ResolvedConfig

SELECT = "id,name,size,cTag,file"


class OneDrive(DriveConnector):
    id = "onedrive"
    version = "1.0.0"
    BASE_URL = "https://graph.microsoft.com"
    HOSTS = ("*.sharepoint.com", "*.1drv.com", "*.livefilestore.com")
    CHECK: ClassVar[tuple[str, Mapping[str, str]]] = ("/v1.0/me/drive", {"$select": "id"})

    def stat(self, cfg: ResolvedConfig, pick: Pick) -> RemoteFile:
        if not pick.drive_id:
            raise ConnectorError("invalid_settings", stream="files")
        body: Any = self.call(
            cfg, "GET", f"/v1.0/drives/{pick.drive_id}/items/{pick.id}", params={"$select": SELECT}
        ).json()
        facet = body.get("file")
        if not isinstance(facet, Mapping):
            raise ConnectorError("invalid_settings", stream="files")  # a folder or a package: no file to read
        tag = body.get("cTag")
        if not isinstance(tag, str) or not tag:
            raise ConnectorError("vendor_error", stream="files")
        size = body.get("size")
        media = facet.get("mimeType")
        return RemoteFile(
            pick.id,
            str(body.get("name") or pick.name),
            tag,
            int(size) if isinstance(size, int) else None,
            media if isinstance(media, str) else None,
            pick.drive_id,
        )

    def download_request(self, cfg: ResolvedConfig, file: RemoteFile) -> tuple[str, str, Mapping[str, Any]]:
        return "GET", f"/v1.0/drives/{file.drive_id}/items/{file.id}/content", {}

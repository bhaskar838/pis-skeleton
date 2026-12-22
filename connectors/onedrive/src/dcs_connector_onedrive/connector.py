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
* **Listing for DCS's picker** (ADR-0148): the owner's OneDrive (``/me/drive/root/children``) and, as folders, the
  SharePoint sites they follow (``/me/followedSites``, ``Sites.Read.All``), each site's document libraries
  (``/sites/{site}/drives``) and their folders (``/drives/{drive}/items/{item}/children``), 200 a page by
  ``@odata.nextLink``. Packages (a OneNote notebook) are neither files nor folders and are left out.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, ClassVar

from dcs_connector_sdk.drive import MAX_ENTRIES, DriveConnector, Entry, Listing, Pick, RemoteFile
from dcs_connector_sdk.rest import ConnectorError
from dcs_connector_sdk.types import ResolvedConfig

SELECT = "id,name,size,cTag,file"
LIST_SELECT = "id,name,size,file,folder,parentReference"
PAGE = "200"
SITE = "site:"  # a followed SharePoint site, listed as a folder of its libraries
ROOT = "root"


def _entry(item: Mapping[str, Any]) -> Entry | None:
    item_id, name = item.get("id"), item.get("name")
    if not isinstance(item_id, str) or not isinstance(name, str):
        return None
    parent = item.get("parentReference")
    drive = parent.get("driveId") if isinstance(parent, Mapping) else None
    size = item.get("size")
    if isinstance(item.get("folder"), Mapping):
        return Entry(item_id, name, True, None, drive if isinstance(drive, str) else None)
    if isinstance(item.get("file"), Mapping):
        return Entry(
            item_id,
            name,
            False,
            size if isinstance(size, int) else None,
            drive if isinstance(drive, str) else None,
        )
    return None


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

    def browse(self, cfg: ResolvedConfig, folder: Pick | None) -> Listing:
        if folder is None:
            own = self._pages(
                cfg, "/v1.0/me/drive/root/children", {"$select": LIST_SELECT, "$top": PAGE}, _entry
            )
            sites = self._pages(cfg, "/v1.0/me/followedSites", {"$select": "id,displayName"}, _site)
            return Listing(own.entries + sites.entries, own.more or sites.more)
        if folder.id.startswith(SITE):
            site = folder.id[len(SITE) :]
            return self._pages(cfg, f"/v1.0/sites/{site}/drives", {"$select": "id,name"}, _library)
        if not folder.drive_id:
            raise ConnectorError("invalid_settings", stream="files")
        path = (
            f"/v1.0/drives/{folder.drive_id}/root/children"
            if folder.id == ROOT
            else f"/v1.0/drives/{folder.drive_id}/items/{folder.id}/children"
        )
        return self._pages(cfg, path, {"$select": LIST_SELECT, "$top": PAGE}, _entry)

    def _pages(
        self,
        cfg: ResolvedConfig,
        path: str,
        params: Mapping[str, str] | None,
        make: Any,
    ) -> Listing:
        entries: list[Entry] = []
        url = path
        while True:
            body: Any = self.call(cfg, "GET", url, params=params).json()
            entries += [e for e in (make(item) for item in body.get("value", [])) if e is not None]
            following = body.get("@odata.nextLink")
            if not isinstance(following, str) or len(entries) >= MAX_ENTRIES:
                return Listing(
                    entries[:MAX_ENTRIES], isinstance(following, str) or len(entries) > MAX_ENTRIES
                )
            # the next page at the address this sync reaches (the vendor simulator's in development)
            url = (
                (cfg.base_url.rstrip("/") + following[len(self.BASE_URL) :])
                if cfg.base_url and following.startswith(self.BASE_URL)
                else following
            )
            params = None


def _site(item: Mapping[str, Any]) -> Entry | None:
    site_id, name = item.get("id"), item.get("displayName")
    if not isinstance(site_id, str) or not isinstance(name, str):
        return None
    return Entry(f"{SITE}{site_id}", f"{name} (SharePoint)", True)


def _library(item: Mapping[str, Any]) -> Entry | None:
    drive_id, name = item.get("id"), item.get("name")
    if not isinstance(drive_id, str) or not isinstance(name, str):
        return None
    return Entry(ROOT, name, True, None, drive_id)

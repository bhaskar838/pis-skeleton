"""Dropbox (P4-T8a, ADR-0147): the files a person picked in Dropbox's Chooser, fetched when they change.

What the connector relies on, from the Dropbox API v2 reference (the synthetic cassettes name it):

* **Signing in**: OAuth through the ``dropbox`` provider (``files.metadata.read``, ``files.content.read`` and the
  check's ``account_info.read``). The Chooser answers each file's API ID (``id:...``), which is its ``path`` in every
  call.
* **A file** (``POST /2/files/get_metadata`` with ``{"path": "id:..."}``): ``content_hash`` changes when its content
  does (``rev`` also with other changes), so DCS compares ``content_hash``; a folder (``.tag`` ``folder``) is refused.
* **Its bytes** (``POST https://content.dropboxapi.com/2/files/download``): the argument in the ``Dropbox-API-Arg``
  header (JSON, non-ASCII escaped), the bytes in the body.
* **Errors**: 409 with ``{"error_summary": "path/not_found/..."}`` for a file gone (read as 404); 401 a token Dropbox
  refused; 429 with ``Retry-After``. A check is ``POST /2/check/user``, which echoes its query.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any, ClassVar

import requests

from dcs_connector_sdk.drive import DriveConnector, Pick, RemoteFile
from dcs_connector_sdk.rest import REQUEST_TIMEOUT_S, ConnectorError
from dcs_connector_sdk.types import CheckResult, ResolvedConfig

CONTENT_HOST = "https://content.dropboxapi.com"
CHECK_QUERY = "dcs"


class Dropbox(DriveConnector):
    id = "dropbox"
    version = "1.0.0"
    BASE_URL = "https://api.dropboxapi.com"
    HOSTS = ("content.dropboxapi.com",)
    CHECK: ClassVar[tuple[str, Mapping[str, str]]] = ("/2/check/user", {})

    def answer_status(self, response: requests.Response) -> int:
        if response.status_code == 409:  # an endpoint's own error: a path not found is the one DCS meets
            try:
                summary = response.json().get("error_summary", "")
            except (ValueError, AttributeError):
                summary = ""
            if isinstance(summary, str) and "not_found" in summary:
                return 404
        return response.status_code

    def check(self, cfg: ResolvedConfig) -> CheckResult:
        """Dropbox's calls are POSTs: ``/2/check/user`` echoes its query when the token is good."""
        if self.settings_errors(cfg):
            return CheckResult(False, "invalid_settings")
        try:
            response = self.session.post(
                self._url(cfg, self.CHECK[0]),
                json={"query": CHECK_QUERY},
                headers=self.headers(cfg),
                timeout=REQUEST_TIMEOUT_S,
            )
        except (requests.ConnectionError, requests.Timeout):
            return CheckResult(False, "unreachable")
        except ConnectorError as exc:
            return CheckResult(False, exc.reason)
        if (status := self.answer_status(response)) >= 400:
            response.status_code = status
            return CheckResult(False, self.reason_for(response))
        try:
            echoed = response.json().get("result")
        except (ValueError, AttributeError):
            return CheckResult(False, "vendor_error")
        return CheckResult(True) if echoed == CHECK_QUERY else CheckResult(False, "vendor_error")

    def stat(self, cfg: ResolvedConfig, pick: Pick) -> RemoteFile:
        body: Any = self.call(cfg, "POST", "/2/files/get_metadata", json={"path": pick.id}).json()
        if body.get(".tag") != "file":
            raise ConnectorError("invalid_settings", stream="files")
        digest = body.get("content_hash")
        if not isinstance(digest, str) or not digest:
            raise ConnectorError("vendor_error", stream="files")
        size = body.get("size")
        return RemoteFile(
            pick.id,
            str(body.get("name") or pick.name),
            digest,
            int(size) if isinstance(size, int) else None,
            None,
        )

    def download_request(self, cfg: ResolvedConfig, file: RemoteFile) -> tuple[str, str, Mapping[str, Any]]:
        content = (
            cfg.base_url or CONTENT_HOST
        )  # the vendor simulator serves both hosts under the connector's base
        arg = json.dumps({"path": file.id}, ensure_ascii=True)
        return "POST", f"{content.rstrip('/')}/2/files/download", {"headers": {"Dropbox-API-Arg": arg}}

"""How an owner picks a drive source's files (P4-T8b, ADR-0148).

* ``picker``: what the page needs. Google Drive: Google Picker in the browser (``drive.file`` reaches only what is
  picked there), with the Google app's client ID, the Picker's API key and app ID from the panel; the browser asks
  Google for its own short-lived token at pick time and keeps it for the Picker alone. OneDrive and Dropbox: DCS's own
  listing (``browse``), so no token reaches a browser. With the vendor simulator, its picker page stands in for
  Google's.
* ``browse``: one folder listed by the acquire worker, the only holder of the source's token (``BrowseDriveWorkflow``);
  the listing comes back sealed with the tenant's key and is opened here for the person who asked, never logged or
  kept.
"""

from __future__ import annotations

import base64
import binascii
import json
import uuid
from datetime import timedelta
from typing import Any, Final

from sqlalchemy import select

from control_api.config.catalog import GOOGLE_PICKER_API_KEY, GOOGLE_PICKER_APP_ID, oauth_client_id_key
from control_api.connectors import _active, _api_source, _holds_credential, _no_credential
from control_api.deps import OrgContext
from control_api.models import TenantKey
from control_api.schemas import DriveEntryOut, DriveListingOut, PickerOut
from control_api.state import AppState, WorkflowUnavailableError
from dcs_common.ids import workflow_id
from dcs_common.problem import ProblemError
from dcs_connector_sdk import simulator
from dcs_connector_sdk.drive import PICKERS
from dcs_contracts.workflows import (
    ACQUIRE_TASK_QUEUE,
    BROWSE_DRIVE_WORKFLOW,
    DRIVE_LISTING_PURPOSE,
    BrowseDriveInput,
    BrowseDriveResult,
    drive_listing_record,
)
from dcs_vault import Sealed, VaultError, build_aad
from dcs_vault import TenantKey as VaultTenantKey

BROWSE_WAIT: Final = timedelta(seconds=30)
DRIVE_FILE_SCOPE: Final = "https://www.googleapis.com/auth/drive.file"


def _unavailable() -> ProblemError:
    return ProblemError(
        503,
        slug="picker-unavailable",
        detail="Picking files from this drive is not set up on this deployment yet.",
    )


async def _drive_source(state: AppState, ctx: OrgContext, source_id: uuid.UUID) -> str:
    async with state.db.org_tx(ctx.org_id, ctx.user.id) as session:
        source = await _api_source(session, ctx, source_id)
        mode = PICKERS.get(source.catalog_id or "")
        if mode is None:
            raise ProblemError(409, slug="not-a-drive", detail="Only a drive source keeps picked files.")
        if not await _holds_credential(session, ctx, source_id):
            raise _no_credential()
    return mode


async def picker(state: AppState, ctx: OrgContext, source_id: uuid.UUID) -> PickerOut:
    _active(ctx)
    mode = await _drive_source(state, ctx, source_id)
    if mode == "browse":
        return PickerOut(mode="browse")
    if state.settings.vendor_simulator_url:
        public = (state.settings.vendor_simulator_public_url or state.settings.vendor_simulator_url).rstrip(
            "/"
        )
        return PickerOut(mode="simulator", url=f"{public}{simulator.PICKER_PATH}google_drive")
    client_id = await state.config.get_str(oauth_client_id_key("google"))
    api_key = await state.config.get_str(GOOGLE_PICKER_API_KEY)
    app_id = await state.config.get_str(GOOGLE_PICKER_APP_ID)
    if not (client_id and api_key and app_id):
        raise _unavailable()
    return PickerOut(
        mode="google", client_id=client_id, api_key=api_key, app_id=app_id, scope=DRIVE_FILE_SCOPE
    )


async def browse(
    state: AppState, ctx: OrgContext, source_id: uuid.UUID, folder: str | None, drive: str | None
) -> DriveListingOut:
    _active(ctx)
    if await _drive_source(state, ctx, source_id) != "browse":
        raise ProblemError(
            409, slug="picked-in-the-browser", detail="This drive's files are picked in its own picker."
        )
    if state.vault is None:
        raise _unavailable()
    request = uuid.uuid4().hex
    try:
        result = await state.workflows.execute(
            BROWSE_DRIVE_WORKFLOW,
            BrowseDriveInput(str(ctx.org_id), ctx.tenant_id, str(source_id), request, folder, drive),
            workflow_id=workflow_id("browse", ctx.tenant_id, f"{source_id}.{request[:12]}"),
            task_queue=ACQUIRE_TASK_QUEUE,
            result_type=BrowseDriveResult,
            execution_timeout=BROWSE_WAIT,
        )
    except WorkflowUnavailableError:
        raise ProblemError(
            503,
            slug="browse-unavailable",
            detail="The drive could not be listed just now. Try again in a minute.",
        ) from None
    if not result.ok:
        return DriveListingOut(entries=[], more=False, reason=result.reason or "vendor_error")
    async with state.db.org_tx(ctx.org_id, ctx.user.id) as session:
        key = (
            await session.execute(select(TenantKey).where(TenantKey.org_id == ctx.org_id))
        ).scalar_one_or_none()
    if key is None or result.ciphertext is None or result.nonce is None:
        raise _unavailable()
    try:
        sealed = Sealed(
            base64.b64decode(result.ciphertext, validate=True),
            base64.b64decode(result.nonce, validate=True),
            build_aad(ctx.tenant_id, DRIVE_LISTING_PURPOSE, drive_listing_record(str(source_id), request)),
        )
        tkey = VaultTenantKey(ctx.tenant_id, key.kms_key_arn, bytes(key.wrapped_dek))
        doc: Any = json.loads(await state.vault.open(tkey, sealed))
    except (binascii.Error, ValueError, VaultError):
        raise ProblemError(
            502, slug="browse-unreadable", detail="The drive's listing could not be read."
        ) from None
    entries = [DriveEntryOut.model_validate(e) for e in doc.get("entries", [])]
    return DriveListingOut(entries=entries, more=bool(doc.get("more")), reason=None)

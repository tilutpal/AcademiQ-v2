"""Admin-only synthetic sandbox import API; no production write permission."""
from __future__ import annotations

import asyncio
from typing import Literal
from fastapi import Depends, FastAPI, HTTPException, Path as APIPath
from pydantic import ConfigDict, Field
from backend.api.upload_preflight import PreflightRequest
from backend.api.upload_extract import ID_PATTERN
from backend.api.upload_stage import stage_directory
from backend.database.import_sandbox import perform_import
from backend.database.import_pilot import PilotError
from backend.database.import_review import preview_service, decision_service


class SandboxRequest(PreflightRequest):
    model_config=ConfigDict(extra="forbid")
    confirmed_synthetic: Literal[True]


class ReviewPreviewRequest(SandboxRequest):
    review_id: int = Field(strict=True,gt=0)


class ReviewDecisionRequest(ReviewPreviewRequest):
    decision: Literal["APPROVE","CLOSE_DUPLICATE"]
    expected_state: str = Field(pattern=r"^[a-f0-9]{64}$")
    note: str = Field(min_length=5,max_length=500)
    inspected_original: Literal[True]


def mount_sandbox_routes(app:FastAPI,require_admin,institution_id:int,*,config=None,storage_root=None,runner=perform_import,preview_runner=preview_service,decision_runner=decision_service):
    root=storage_root if storage_root is not None else stage_directory(institution_id)
    lock=asyncio.Lock()

    @app.post("/api/v1/admin/uploads/{stage_id}/sandbox-import",tags=["Synthetic import demo"])
    async def submit(body:SandboxRequest,stage_id:str=APIPath(pattern=ID_PATTERN),principal=Depends(require_admin)):
        if config is None or principal.role!="ADMIN" or principal.institution_id!=institution_id:
            raise HTTPException(403,"Administrator scope and enabled import demo required.")
        if lock.locked():
            raise HTTPException(429,"Another synthetic import is running.")
        request=PreflightRequest(run_id=body.run_id,run_kind=body.run_kind)
        async with lock:
            try:
                return await asyncio.to_thread(runner,config,root,stage_id,request)
            except (PilotError,ValueError,TypeError,KeyError,OSError):
                raise HTTPException(409,"Source or staged run lacks a matching, reconciled synthetic reference. No live database change.") from None
            except Exception:
                raise HTTPException(503,"Sandbox import unavailable; check connection and retry the same run. No live database change.") from None

    @app.post("/api/v1/admin/uploads/{stage_id}/sandbox-review/preview",tags=["Synthetic review demo"])
    async def preview(body:ReviewPreviewRequest,stage_id:str=APIPath(pattern=ID_PATTERN),principal=Depends(require_admin)):
        if config is None or principal.role!="ADMIN" or principal.institution_id!=institution_id:
            raise HTTPException(403,"Administrator scope and enabled import demo required.")
        if lock.locked():raise HTTPException(429,"Another synthetic operation is running.")
        request=PreflightRequest(run_id=body.run_id,run_kind=body.run_kind)
        async with lock:
            try:return await asyncio.to_thread(preview_runner,config,root,stage_id,request,body.review_id)
            except (PilotError,ValueError,TypeError,KeyError,OSError):
                raise HTTPException(409,"Synthetic review or source no longer reconciles.") from None
            except Exception:
                raise HTTPException(503,"Synthetic review preview unavailable.") from None

    @app.post("/api/v1/admin/uploads/{stage_id}/sandbox-review/decision",tags=["Synthetic review demo"])
    async def decision(body:ReviewDecisionRequest,stage_id:str=APIPath(pattern=ID_PATTERN),principal=Depends(require_admin)):
        if config is None or principal.role!="ADMIN" or principal.institution_id!=institution_id:
            raise HTTPException(403,"Administrator scope and enabled import demo required.")
        username=getattr(principal,"username",None)
        if not isinstance(username,str) or not username.strip() or len(username)>117:
            raise HTTPException(403,"Authenticated reviewer identity required.")
        if lock.locked():raise HTTPException(429,"Another synthetic operation is running.")
        request=PreflightRequest(run_id=body.run_id,run_kind=body.run_kind)
        async with lock:
            try:return await asyncio.to_thread(decision_runner,config,root,stage_id,request,body.review_id,
                                                body.decision,body.expected_state,body.note,"demo-admin:"+username)
            except (PilotError,ValueError,TypeError,KeyError,OSError):
                raise HTTPException(409,"Review changed or decision is blocked. Refresh the preview.") from None
            except Exception:
                raise HTTPException(503,"Synthetic decision unavailable. Check demo permissions and refresh before retrying.") from None

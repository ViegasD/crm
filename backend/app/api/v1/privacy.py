"""Workspace-admin interface for privacy requests and audit."""

from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, StringConstraints, field_validator
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.dependencies import require_roles
from app.models.workspace import User
from app.services import privacy


router = APIRouter(prefix="/workspaces/{workspace_id}/privacy", tags=["privacy"])
Admin = Annotated[User, Depends(require_roles("admin"))]
Database = Annotated[AsyncSession, Depends(get_db)]
Limit = Annotated[int, Query(ge=1, le=100)]
Offset = Annotated[int, Query(ge=0)]
RequestKind = Literal["export", "anonymize", "group_erase"]
RequestStatus = Literal["pending", "verified", "erasing", "completed", "rejected"]
Consent = Literal["unrecorded", "granted", "withdrawn"]


class CreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    contact_id: UUID
    kind: RequestKind


class SubjectUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    consent: Consent | None = None
    retention_hold: bool | None = None


GroupPhone = Annotated[str, StringConstraints(pattern=r"^[1-9][0-9]{7,14}$")]


class ExportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirmed_group_phone: GroupPhone | None = None


class PreviewGroupErase(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirmed_group_phone: GroupPhone


class Confirmation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    confirmed: Literal[True]

    @field_validator("confirmed", mode="before")
    @classmethod
    def exactly_true(cls, value):
        if value is not True:
            raise ValueError("A ação requer confirmação explícita.")
        return value


class ConfirmGroupErase(Confirmation):
    confirmed_group_phone: GroupPhone
    scope: Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]


@router.get("/requests")
async def requests(
    workspace_id: UUID, user: Admin, db: Database, response: Response, contact_id: UUID | None = None,
    status: RequestStatus | None = None, offset: Offset = 0, limit: Limit = 50,
):
    response.headers["Cache-Control"] = "no-store"
    return await privacy.list_requests(db, workspace_id, contact_id=contact_id, status=status, offset=offset, limit=limit)


@router.post("/requests", status_code=201)
async def create(workspace_id: UUID, body: CreateRequest, user: Admin, db: Database):
    return await privacy.create_request(db, workspace_id, user.id, body.contact_id, body.kind)


@router.patch("/subjects/{contact_id}")
async def set_subject(workspace_id: UUID, contact_id: UUID, body: SubjectUpdate, user: Admin, db: Database):
    changes = body.model_dump(exclude_none=True)
    if not changes:
        raise HTTPException(422, "Informe um estado de consentimento ou retenção.")
    return await privacy.update_subject(db, workspace_id, user.id, contact_id, changes)


@router.get("/subjects/{contact_id}")
async def get_subject(workspace_id: UUID, contact_id: UUID, user: Admin, db: Database, response: Response):
    response.headers["Cache-Control"] = "no-store"
    return await privacy.get_subject(db, workspace_id, contact_id)


@router.post("/requests/{request_id}/verify")
async def verify(workspace_id: UUID, request_id: UUID, body: Confirmation, user: Admin, db: Database):
    return await privacy.review_request(db, workspace_id, user.id, request_id, "verify")


@router.post("/requests/{request_id}/reject")
async def reject(workspace_id: UUID, request_id: UUID, body: Confirmation, user: Admin, db: Database):
    return await privacy.review_request(db, workspace_id, user.id, request_id, "reject")


@router.post("/requests/{request_id}/export")
async def export(
    workspace_id: UUID, request_id: UUID, user: Admin, db: Database,
    format: Literal["json", "zip"] = "json", body: ExportRequest | None = None,
):
    payload, archive = await privacy.export_subject(
        db, workspace_id, user.id, request_id, include_files=format == "zip",
        group_phone=body.confirmed_group_phone if body else None,
    )
    headers = {
        "Cache-Control": "no-store",
        "Content-Disposition": f'attachment; filename="crm-privacy-{request_id}.{format}"',
        "X-Content-Type-Options": "nosniff",
    }
    response = (Response(archive, media_type="application/zip", headers=headers) if archive is not None
                else JSONResponse(jsonable_encoder(payload), headers=headers))
    await db.commit()
    return response


@router.post("/requests/{request_id}/anonymize")
async def anonymize(workspace_id: UUID, request_id: UUID, body: Confirmation, user: Admin, db: Database):
    result = await privacy.anonymize_subject(db, workspace_id, user.id, request_id)
    await db.commit()
    return result


@router.post("/requests/{request_id}/group-scope")
async def scope_group(
    workspace_id: UUID, request_id: UUID, body: PreviewGroupErase, user: Admin, db: Database, response: Response,
):
    response.headers["Cache-Control"] = "no-store"
    return await privacy.preview_group_erase(db, workspace_id, user.id, request_id, body.confirmed_group_phone)


@router.post("/requests/{request_id}/anonymize-group")
async def anonymize_group(workspace_id: UUID, request_id: UUID, body: ConfirmGroupErase, user: Admin, db: Database):
    result = await privacy.anonymize_group(db, workspace_id, user.id, request_id, body.confirmed_group_phone, body.scope)
    await db.commit()
    return result


@router.get("/audit")
async def audit(
    workspace_id: UUID, user: Admin, db: Database, response: Response, action: str | None = None,
    request_id: UUID | None = None, contact_id: UUID | None = None, offset: Offset = 0, limit: Limit = 50,
):
    response.headers["Cache-Control"] = "no-store"
    return await privacy.list_audit(
        db, workspace_id, action=action, request_id=request_id, contact_id=contact_id, offset=offset, limit=limit,
    )

"""Agent actions and public redemption for official WhatsApp continuation."""

from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Request, Response
from pydantic import BaseModel, Field, SecretStr, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.dependencies import require_workspace_member
from app.models.workspace import User
from app.schemas.webchat import SessionOut
from app.services import webchat_continuity as continuity
from app.websocket.manager import manager


router = APIRouter(tags=["webchat-continuity"])
DB = Annotated[AsyncSession, Depends(get_db)]
Member = Annotated[User, Depends(require_workspace_member)]
Authorization = Annotated[str, Header()]
AGENT_PATH = "/workspaces/{workspace_id}/conversations/{conversation_id}/webchat-continuity"
PUBLIC_PATH = "/public/webchat/sites/{site_id}/continuity"


class EligibleSite(BaseModel):
    model_config = {"from_attributes": True}

    id: UUID
    display_name: str


class RelatedProtocol(BaseModel):
    conversation_id: UUID
    channel: str


class IssueInvitation(BaseModel):
    model_config = {"extra": "forbid"}

    site_id: UUID


class InvitationQueued(BaseModel):
    invitation_id: UUID
    message_id: UUID
    expires_at: datetime


class RedeemInvitation(BaseModel):
    model_config = {"extra": "forbid", "hide_input_in_errors": True}

    token: SecretStr = Field(min_length=43, max_length=43)


class DeviceHandoffOut(BaseModel):
    token: str
    expires_at: datetime


async def _redemption_body(request: Request) -> RedeemInvitation:
    if request.headers.get("Content-Type", "").split(";", 1)[0].strip().lower() != "application/json":
        raise continuity.unavailable()
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > 256:
            raise continuity.unavailable()
        body.extend(chunk)
    try:
        return RedeemInvitation.model_validate_json(body)
    except ValidationError:
        raise continuity.unavailable() from None


@router.get(AGENT_PATH + "/sites", response_model=list[EligibleSite])
async def list_sites(workspace_id: UUID, conversation_id: UUID, db: DB, actor: Member, response: Response):
    response.headers["Cache-Control"] = "no-store"
    return await continuity.available_sites(db, workspace_id, conversation_id, actor.id)


@router.get("/workspaces/{workspace_id}/conversations/{conversation_id}/document-requests")
async def document_requests(workspace_id: UUID, conversation_id: UUID, db: DB, actor: Member, response: Response):
    from app.services.conversation_service import get_visible_conversation_or_404
    from app.services.document_requests import requests_for_inbox

    thread = await get_visible_conversation_or_404(db, workspace_id, conversation_id, actor.id)
    response.headers["Cache-Control"] = "no-store"
    return {"items": await requests_for_inbox(db, thread, actor.id)}


@router.get(AGENT_PATH + "/linked", response_model=RelatedProtocol | None)
async def linked(workspace_id: UUID, conversation_id: UUID, db: DB, actor: Member, response: Response):
    response.headers["Cache-Control"] = "no-store"
    return await continuity.linked_protocol(db, workspace_id, conversation_id, actor.id)


@router.post(AGENT_PATH, response_model=InvitationQueued, status_code=202)
async def issue(workspace_id: UUID, conversation_id: UUID, body: IssueInvitation, db: DB, actor: Member):
    invite = await continuity.issue(db, workspace_id, conversation_id, actor.id, body.site_id)
    return InvitationQueued(invitation_id=invite.id, message_id=invite.message_id, expires_at=invite.expires_at)


@router.post(PUBLIC_PATH + "/redeem", response_model=SessionOut, status_code=201)
async def redeem(site_id: UUID, request: Request, response: Response, db: DB):
    body = await _redemption_body(request)
    session, conversation, token = await continuity.redeem(db, site_id, body.token.get_secret_value())
    result = SessionOut(messages=[], closed=False, resume_token=token, expires_at=session.expires_at)
    await db.commit()
    if not conversation.is_private:
        await manager.broadcast(str(conversation.workspace_id), {
            "type": "conversation.updated", "conversation_id": str(conversation.id),
        })
    response.headers.update(continuity.PUBLIC_HEADERS)
    return result


@router.post(PUBLIC_PATH + "/handoff", response_model=DeviceHandoffOut, status_code=201)
async def issue_handoff(site_id: UUID, response: Response, db: DB, authorization: Authorization = ""):
    token, expires_at = await continuity.issue_device_handoff(db, site_id, authorization)
    await db.commit()
    response.headers.update(continuity.PUBLIC_HEADERS)
    return DeviceHandoffOut(token=token, expires_at=expires_at)


@router.post(PUBLIC_PATH + "/handoff/redeem", response_model=SessionOut)
async def redeem_handoff(site_id: UUID, request: Request, response: Response, db: DB):
    body = await _redemption_body(request)
    session, token = await continuity.redeem_device_handoff(db, site_id, body.token.get_secret_value())
    result = SessionOut(messages=[], closed=False, resume_token=token, expires_at=session.expires_at)
    await db.commit()
    response.headers.update(continuity.PUBLIC_HEADERS)
    return result


@router.post(PUBLIC_PATH + "/logout", status_code=204, response_class=Response)
async def logout(site_id: UUID, db: DB, authorization: Authorization = ""):
    await continuity.logout_device(db, site_id, authorization)
    await db.commit()
    return Response(status_code=204, headers=continuity.PUBLIC_HEADERS)

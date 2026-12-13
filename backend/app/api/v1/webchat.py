"""Workspace webchat settings and the anonymous public chat API."""

import asyncio
from typing import Annotated
from urllib.parse import quote
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.dependencies import require_roles, require_workspace_member
from app.models.channel import ChannelAccount
from app.models.enums import ChannelType
from app.models.webchat import WebchatSite
from app.models.workspace import User
from app.schemas.webchat import CapturedLeadOut, CustomerMessage, PublicMessage, PublicSite, SessionCreate, SessionOut, SiteCreate, SiteOut, SiteUpdate, Transcript
from app.services import service_booking, webchat
from app.services.conversation_service import get_visible_conversation_or_404
from app.websocket.manager import manager


router = APIRouter(tags=["webchat"])
DB = Annotated[AsyncSession, Depends(get_db)]
Admin = Annotated[User, Depends(require_roles("owner", "admin"))]
Member = Annotated[User, Depends(require_workspace_member)]
Authorization = Annotated[str, Header(max_length=100)]
MANAGEMENT = "/workspaces/{workspace_id}/webchat/sites"
PUBLIC = "/public/webchat/sites/{site_id}"
BODY_BYTES = 12_288


def _site_out(site):
    return SiteOut.model_validate({**vars(site), "widget_path": f"/webchat/{site.id}"})


@router.get(MANAGEMENT, response_model=list[SiteOut])
async def list_sites(workspace_id: UUID, db: DB, admin: Admin):
    rows = await db.scalars(select(WebchatSite).where(
        WebchatSite.workspace_id == workspace_id,
    ).order_by(WebchatSite.created_at, WebchatSite.id))
    return [_site_out(site) for site in rows]


@router.post(MANAGEMENT, response_model=SiteOut, status_code=201)
async def create_site(workspace_id: UUID, body: SiteCreate, db: DB, admin: Admin):
    channel_id = await db.scalar(select(ChannelAccount.id).where(
        ChannelAccount.workspace_id == workspace_id,
        ChannelAccount.id == body.channel_account_id,
        ChannelAccount.channel_type == ChannelType.live_chat,
    ))
    if channel_id is None:
        raise HTTPException(422, "Selecione um canal de chat deste espaço de trabalho.")
    capture = await webchat.capture_configuration(db, workspace_id, body.lead_capture)
    site = WebchatSite(workspace_id=workspace_id, **body.model_dump(exclude={"lead_capture"}), **capture)
    db.add(site)
    await db.flush()
    return _site_out(site)


@router.patch(MANAGEMENT + "/{site_id}", response_model=SiteOut)
async def update_site(workspace_id: UUID, site_id: UUID, body: SiteUpdate, db: DB, admin: Admin):
    site = await db.scalar(select(WebchatSite).where(
        WebchatSite.workspace_id == workspace_id, WebchatSite.id == site_id,
    ).with_for_update())
    if site is None:
        raise HTTPException(404, "Configuração de chat não encontrada.")
    values = body.model_dump(exclude_unset=True, exclude={"lead_capture"})
    if any(value is None for value in values.values()):
        raise HTTPException(422, "Informe valores válidos para a configuração do chat.")
    if "lead_capture" in body.model_fields_set:
        values.update(await webchat.capture_configuration(db, workspace_id, body.lead_capture))
    for field, value in values.items():
        setattr(site, field, value)
    await db.flush()
    return _site_out(site)


@router.get("/workspaces/{workspace_id}/conversations/{conversation_id}/webchat-lead-capture", response_model=CapturedLeadOut)
async def read_lead_capture(workspace_id: UUID, conversation_id: UUID, response: Response, db: DB, member: Member):
    conversation = await get_visible_conversation_or_404(db, workspace_id, conversation_id, member.id)
    fields = await webchat.read_lead_capture(db, conversation)
    if not fields:
        raise HTTPException(404, "Dados comerciais do chat indisponíveis.")
    response.headers["Cache-Control"] = "no-store"
    return CapturedLeadOut(fields=fields)


async def _public_json(request: Request, schema):
    if request.headers.get("Content-Type", "").split(";", 1)[0].strip().lower() != "application/json":
        raise HTTPException(415, "Envie dados em JSON.")
    chunks = bytearray()
    async for chunk in request.stream():
        if len(chunk) + len(chunks) > BODY_BYTES:
            raise HTTPException(413, "A mensagem excede o tamanho permitido.")
        chunks.extend(chunk)
    try:
        return schema.model_validate_json(chunks)
    except ValidationError as error:
        raise HTTPException(422, "Informe os dados solicitados e uma mensagem válida.") from error


async def _publish_inbox(conversation, message):
    if conversation.is_private:
        return
    workspace_id = str(conversation.workspace_id)
    conversation_id = str(conversation.id)
    await manager.broadcast(workspace_id, {"type": "conversation.updated", "conversation_id": conversation_id})
    await manager.broadcast(workspace_id, {
        "type": "message.new", "conversation_id": conversation_id, "message_id": str(message.id),
    })


@router.get(PUBLIC, response_model=PublicSite)
async def public_site(site_id: UUID, response: Response, db: DB):
    site, _ = await webchat.get_public_site(db, site_id)
    response.headers["Cache-Control"] = "no-store"
    result = PublicSite.model_validate(site)
    if result.lead_capture_fields and await webchat.active_lead_stage(db, site.workspace_id, site.lead_stage_id) is None:
        result.lead_capture_fields = []
    return result


@router.post(PUBLIC + "/sessions", response_model=SessionOut, status_code=201,
             responses={200: {"model": SessionOut, "description": "Abertura repetida"}})
async def open_session(site_id: UUID, request: Request, response: Response, db: DB):
    body = await _public_json(request, SessionCreate)
    host = request.client.host if request.client else "unknown"
    session, conversation, message, token, created = await webchat.create_session(db, site_id, body, host)
    result = SessionOut(
        messages=[webchat.public_message(message)], closed=False, resume_token=token, expires_at=session.expires_at,
    )
    await db.commit()
    if created:
        await _publish_inbox(conversation, message)
    else:
        response.status_code = 200
    response.headers["Cache-Control"] = "no-store"
    return result


@router.get(PUBLIC + "/messages", response_model=Transcript)
async def read_messages(site_id: UUID, response: Response, db: DB, authorization: Authorization = ""):
    messages, closed = await webchat.get_transcript(db, site_id, authorization)
    response.headers["Cache-Control"] = "no-store"
    return Transcript(messages=messages, closed=closed)


@router.get(PUBLIC + "/messages/{message_id}/attachment", response_class=Response)
async def download_attachment(site_id: UUID, message_id: UUID, db: DB, authorization: Authorization = ""):
    filename, content = await webchat.download_agent_attachment(db, site_id, authorization, message_id)
    return Response(content, media_type="application/octet-stream", headers={
        "Cache-Control": "no-store",
        "Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename, safe='')}",
        "X-Content-Type-Options": "nosniff",
    })


@router.post(PUBLIC + "/messages", response_model=PublicMessage, status_code=201)
async def post_message(site_id: UUID, request: Request, response: Response, db: DB, authorization: Authorization = ""):
    body = await _public_json(request, CustomerMessage)
    conversation, message, created = await webchat.receive_customer_message(
        db, site_id, authorization, body.client_message_id, body.content,
    )
    result = webchat.public_message(message)
    await db.commit()
    if created:
        await _publish_inbox(conversation, message)
    else:
        response.status_code = 200
    response.headers["Cache-Control"] = "no-store"
    return result


@router.get(PUBLIC + "/document-requests")
async def list_document_requests(site_id: UUID, response: Response, db: DB, authorization: Authorization = ""):
    from app.services.document_requests import pending_for_visitor

    session, conversation = await webchat.resume_session(db, site_id, authorization)
    await webchat.enforce_rate(db, site_id, f"requests:{session.id}", 30)
    response.headers["Cache-Control"] = "no-store"
    return {"items": await pending_for_visitor(db, session, conversation)}


class ConfirmBooking(BaseModel):
    model_config = ConfigDict(extra="forbid")
    slot_id: UUID


@router.get(PUBLIC + "/booking-requests")
async def list_booking_requests(site_id: UUID, response: Response, db: DB, authorization: Authorization = ""):
    session, conversation = await webchat.resume_session(db, site_id, authorization)
    await webchat.enforce_rate(db, site_id, f"bookings:{session.id}", 30)
    response.headers["Cache-Control"] = "no-store"
    return {"items": await service_booking.for_visitor(db, session, conversation)}


@router.post(PUBLIC + "/booking-requests/{request_id}/confirm")
async def confirm_booking(site_id: UUID, request_id: UUID, request: Request, response: Response, db: DB,
                          authorization: Authorization = ""):
    from app.services.webchat_continuity import _pin_contact

    body = await _public_json(request, ConfirmBooking)
    session, conversation = await webchat.resume_session(db, site_id, authorization)
    await webchat.enforce_rate(db, site_id, f"book:{session.id}", 12)
    # Commit the attempt counter even when the slot or request is rejected.
    workspace_id, contact_id = conversation.workspace_id, conversation.contact_id
    await db.commit()
    if not await _pin_contact(db, workspace_id, contact_id):
        raise webchat.unavailable()
    session, conversation = await webchat.resume_session(db, site_id, authorization, lock=True)
    if (conversation.workspace_id, conversation.contact_id) != (workspace_id, contact_id):
        raise webchat.unavailable()
    response.headers["Cache-Control"] = "no-store"
    return await service_booking.confirm(db, session, conversation, request_id, body.slot_id)


@router.post(PUBLIC + "/attachments/{client_message_id}", response_model=PublicMessage, status_code=201)
async def post_file(site_id: UUID, client_message_id: UUID, request: Request, response: Response, db: DB,
                    filename: Annotated[str, Query(max_length=200)], authorization: Authorization = "",
                    document_request_id: UUID | None = None):
    await webchat.resume_session(db, site_id, authorization)
    await db.commit()
    mime = request.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
    if mime not in webchat.UPLOAD_FORMATS:
        raise HTTPException(415, "Use arquivos PDF, PNG ou JPEG.")
    content = bytearray()
    try:
        async with asyncio.timeout(15):
            async for chunk in request.stream():
                if len(content) + len(chunk) > webchat.UPLOAD_LIMIT:
                    raise HTTPException(413, "O arquivo ultrapassa 5 MB.")
                content.extend(chunk)
    except TimeoutError:
        raise HTTPException(408, "O envio demorou para concluir.") from None
    conversation, message, created = await webchat.receive_customer_file(
        db, site_id, authorization, client_message_id, mime, filename, bytes(content),
        document_request_id=document_request_id,
    )
    result = webchat.public_message(message)
    await db.commit()
    if created:
        await _publish_inbox(conversation, message)
    else:
        response.status_code = 200
    response.headers["Cache-Control"] = "no-store"
    return result

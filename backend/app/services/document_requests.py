"""Match a guided upload to a verified Webchat session and preserve the demand reference."""

from datetime import datetime, timedelta, timezone
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import and_, or_, select, update

from app.models.conversation import Conversation, Message
from app.models.document_request import DocumentRequest
from app.models.enums import ConversationStatus, FlowExecStatus
from app.models.flow import Flow, FlowExecution
from app.models.service_operations import ServiceOperationEvent
from app.models.webchat_continuity import WebchatContinuity


def now():
    return datetime.now(timezone.utc)


async def create(db, source, execution, demand_id, title):
    from app.services import webchat_continuity

    record = DocumentRequest(
        workspace_id=source.workspace_id, conversation_id=source.id, contact_id=source.contact_id,
        execution_id=execution.id, demand_id=demand_id, title=title, expires_at=now() + timedelta(days=3),
    )
    db.add(record)
    await db.flush()
    try:
        async with db.begin_nested():
            invite = await webchat_continuity.issue_for_document_request(db, source, record)
            if invite:
                record.invitation_id = invite.id
    except HTTPException as failure:
        if failure.status_code not in {404, 409, 422, 503}:
            raise
        await db.refresh(record)
    return record


async def validate_automatic_invitation(db, request_id, invite, source):
    return await automatic_invitation(db, DocumentRequest, request_id, invite, source,
                                      DocumentRequest.received_at.is_(None))


async def automatic_invitation(db, model, request_id, invite, source, pending):
    try:
        key = UUID(request_id)
    except (TypeError, AttributeError, ValueError):
        return False
    query = select(model.id).join(FlowExecution, and_(
        FlowExecution.id == model.execution_id, FlowExecution.workspace_id == model.workspace_id,
        FlowExecution.conversation_id == model.conversation_id, FlowExecution.status == FlowExecStatus.completed,
    )).join(Flow, and_(
        Flow.id == FlowExecution.flow_id, Flow.workspace_id == model.workspace_id,
        Flow.channel_account_id == source.channel_account_id,
        Flow.version == FlowExecution.variables["flow_version"].as_integer(), Flow.active.is_(True),
    )).where(
        model.id == key, model.invitation_id == invite.id,
        model.workspace_id == invite.workspace_id, model.conversation_id == source.id,
        model.contact_id == source.contact_id, model.revoked_at.is_(None),
        pending, model.expires_at > now(),
    )
    return await db.scalar(query) is not None


def verified_requests(model, session, conversation):
    source = Conversation.__table__.alias("request_source")
    return select(model).join(WebchatContinuity, and_(
        WebchatContinuity.session_id == session.id, WebchatContinuity.site_id == session.site_id,
        WebchatContinuity.contact_id == session.contact_id, WebchatContinuity.workspace_id == conversation.workspace_id,
        WebchatContinuity.source_conversation_id == model.conversation_id,
        WebchatContinuity.redeemed_at.is_not(None), WebchatContinuity.revoked_at.is_(None),
    )).join(source, and_(
        source.c.id == model.conversation_id, source.c.workspace_id == model.workspace_id,
        source.c.contact_id == model.contact_id, source.c.channel_account_id == WebchatContinuity.source_channel_id,
    )).where(
        model.workspace_id == conversation.workspace_id, model.contact_id == session.contact_id,
        model.revoked_at.is_(None), source.c.is_private == conversation.is_private,
    )


def visitor_summary(row):
    return {"id": row.id, "title": row.title, "status": "received" if row.received_at else "pending"}


async def pending_for_visitor(db, session, conversation):
    if conversation.status == ConversationStatus.resolved:
        return []
    rows = await db.scalars(verified_requests(DocumentRequest, session, conversation).where(
        or_(DocumentRequest.received_at.is_not(None), DocumentRequest.expires_at > now()),
    ).order_by(DocumentRequest.created_at.desc()).limit(30))
    return [visitor_summary(row) for row in rows]


async def lock_request(db, session, conversation, request_id):
    request = await db.scalar(verified_requests(DocumentRequest, session, conversation).where(
        DocumentRequest.id == request_id,
    ).with_for_update(of=DocumentRequest))
    if request is None:
        raise HTTPException(404, "Solicitação de documento indisponível neste atendimento.")
    if request.received_at or request.expires_at <= now():
        raise HTTPException(409, "A solicitação já foi atendida ou expirou.")
    return request


def received(db, request, message):
    request.message_id = message.id
    request.received_at = now()
    db.add(ServiceOperationEvent(
        workspace_id=request.workspace_id, conversation_id=request.conversation_id, contact_id=request.contact_id,
        resource_id=request.id, source="webchat", action="flow_document_received",
        result={"title": request.title, "demand_id": str(request.demand_id), "message_id": str(message.id)},
    ))


async def revoke_for_contact(db, workspace_id, contact_id):
    await db.execute(update(DocumentRequest).where(
        DocumentRequest.workspace_id == workspace_id, DocumentRequest.contact_id == contact_id,
        DocumentRequest.revoked_at.is_(None), DocumentRequest.received_at.is_(None),
    ).values(revoked_at=now()))


async def requests_for_inbox(db, thread, actor_id):
    from app.services.conversation_service import conversation_visible_to

    rows = (await db.execute(select(DocumentRequest, Message.id, Conversation.id)
        .outerjoin(Message, and_(Message.id == DocumentRequest.message_id, Message.workspace_id == DocumentRequest.workspace_id,
                                 Message.sender_id == DocumentRequest.contact_id))
        .outerjoin(Conversation, and_(Conversation.id == Message.conversation_id,
                                      Conversation.workspace_id == DocumentRequest.workspace_id,
                                      Conversation.contact_id == DocumentRequest.contact_id,
                                      conversation_visible_to(actor_id)))
        .where(DocumentRequest.workspace_id == thread.workspace_id, DocumentRequest.conversation_id == thread.id,
               DocumentRequest.contact_id == thread.contact_id)
        .order_by(DocumentRequest.created_at.desc()).limit(30))).all()
    return [{
        **visitor_summary(record),
        "status": ("received" if record.received_at else "revoked" if record.revoked_at else
                   "expired" if record.expires_at <= now() else "pending"),
        "demand_id": record.demand_id, "received_at": record.received_at,
        "received_conversation_id": visible_id, "received_message_id": message_id if visible_id else None,
    } for record, message_id, visible_id in rows]

"""Draft and authorize marketing campaigns for the scoped WhatsApp outbox."""

from datetime import datetime, timezone
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.dependencies import require_roles
from app.models.audit import SecurityAuditLog
from app.models.campaign import Campaign, CampaignPermission, CampaignTarget
from app.models.channel import ChannelAccount
from app.models.contact import Contact
from app.models.conversation import Conversation, Message
from app.models.workspace import User
from app.schemas.message import SendMessageRequest, WhatsAppTemplateRequest
from app.services.campaigns import PHONE, eligible_protocols, set_permission
from app.services.shared_whatsapp import active, enrolled, inbound_peer, queue_message
from app.services.whatsapp_templates import list_approved_templates, prepare_template

router = APIRouter(prefix="/workspaces/{workspace_id}/campaigns", tags=["campaigns"])
DB = Annotated[AsyncSession, Depends(get_db)]
Manager = Annotated[User, Depends(require_roles("admin", "supervisor"))]
MAX_RECIPIENTS = 20
MAX_DAYS = 1


class PermissionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    channel_id: UUID
    conversation_id: UUID
    granted: bool
    source: Literal["form", "conversation", "in_person"]
    confirmed: Literal[True]


class DraftInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
    channel_id: UUID
    conversation_ids: list[UUID] = Field(min_length=1, max_length=MAX_RECIPIENTS)
    template: WhatsAppTemplateRequest


class LaunchInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirmed: Literal[True]


def _campaign_out(campaign):
    return {
        "id": campaign.id, "name": campaign.name, "status": campaign.status,
        "channel_id": campaign.channel_account_id, "created_at": campaign.created_at,
        "recipient_count": campaign.recipient_count,
    }


def _audit(db, user_id, workspace_id, campaign_id, action):
    db.add(SecurityAuditLog(workspace_id=workspace_id, user_id=user_id,
                            action=action, target_id=campaign_id, target_type="whatsapp_campaign"))


def _display_contact(name):
    return "Contato WhatsApp" if PHONE.fullmatch(name) else name


async def _channel(db, workspace_id, channel_id):
    channel = await db.get(ChannelAccount, channel_id)
    if not channel or channel.workspace_id != workspace_id or not enrolled(channel) or not active(channel):
        raise HTTPException(404, "Canal oficial do WhatsApp indisponível para campanhas.")
    return channel


async def _draft(db, workspace_id, campaign_id, *, lock=False):
    statement = select(Campaign).where(Campaign.workspace_id == workspace_id, Campaign.id == campaign_id)
    campaign = await db.scalar(statement.with_for_update() if lock else statement)
    if campaign is None:
        raise HTTPException(404, "Campanha não encontrada.")
    return campaign


@router.get("/channels")
async def channels(workspace_id: UUID, db: DB, actor: Manager):
    rows = await db.scalars(select(ChannelAccount).where(
        ChannelAccount.workspace_id == workspace_id, ChannelAccount.provider == "meta_cloud",
    ).order_by(ChannelAccount.display_name))
    return [{"id": channel.id, "name": channel.display_name}
            for channel in rows if enrolled(channel) and active(channel)]


@router.get("/templates")
async def templates(workspace_id: UUID, channel_id: UUID, db: DB, actor: Manager, after: str | None = None):
    channel = await _channel(db, workspace_id, channel_id)
    catalog = await list_approved_templates(db, channel, after=after)
    return {"after": catalog.get("after"), "items": [
        item for item in catalog["items"] if item.get("category") == "MARKETING" and item.get("automation_eligible")
    ]}


@router.get("/audience")
async def audience(workspace_id: UUID, channel_id: UUID, db: DB, actor: Manager,
                   query: Annotated[str, Query(max_length=100)] = "",
                   offset: Annotated[int, Query(ge=0, le=10_000)] = 0):
    await _channel(db, workspace_id, channel_id)
    statement = eligible_protocols(workspace_id, channel_id)
    if query.strip():
        pattern = query.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        statement = statement.where(Contact.name.ilike(f"%{pattern}%", escape="\\"))
    rows = (await db.execute(statement.order_by(Conversation.updated_at.desc(), Conversation.id).offset(offset).limit(26))).all()
    return {"next_offset": offset + 25 if len(rows) > 25 else None, "items": [{
        "conversation_id": conversation.id, "name": _display_contact(contact.name), "last_four": inbound_peer(conversation)[0][-4:],
        "permission": "granted" if permission and permission.granted else "withdrawn" if permission else "unrecorded",
    } for conversation, contact, permission in rows[:25]]}


@router.put("/permission")
async def record_permission(workspace_id: UUID, body: PermissionInput, db: DB, actor: Manager):
    await _channel(db, workspace_id, body.channel_id)
    row = (await db.execute(eligible_protocols(workspace_id, body.channel_id).where(
        Conversation.id == body.conversation_id,
    ).with_for_update(of=Contact))).one_or_none()
    if row is None:
        raise HTTPException(404, "Contato sem número de WhatsApp verificado nesta conversa.")
    conversation, contact, permission = row
    if permission is None or permission.granted != body.granted:
        await set_permission(
            db, workspace_id=workspace_id, channel_id=body.channel_id, contact_id=contact.id,
            number=inbound_peer(conversation)[0], actor_id=actor.id, granted=body.granted, source=body.source,
        )
        _audit(db, actor.id, workspace_id, contact.id, "whatsapp_campaign_granted" if body.granted else "whatsapp_campaign_withdrawn")
    return {"permission": "granted" if body.granted else "withdrawn"}


@router.get("")
async def list_campaigns(workspace_id: UUID, db: DB, actor: Manager):
    rows = await db.scalars(select(Campaign).where(Campaign.workspace_id == workspace_id)
                            .order_by(Campaign.created_at.desc(), Campaign.id).limit(50))
    return [_campaign_out(campaign) for campaign in rows]


@router.post("", status_code=201)
async def create_campaign(workspace_id: UUID, body: DraftInput, db: DB, actor: Manager):
    if len(set(body.conversation_ids)) != len(body.conversation_ids):
        raise HTTPException(422, "Selecione cada conversa uma vez.")
    channel = await _channel(db, workspace_id, body.channel_id)
    _, approved_message, _ = await prepare_template(db, channel, body.template, campaign=True)
    rows = (await db.execute(eligible_protocols(workspace_id, channel.id).where(
        Conversation.id.in_(body.conversation_ids),
        CampaignPermission.granted.is_(True),
    ))).all()
    if len(rows) != len(body.conversation_ids) or len({item[2].number for item in rows}) != len(rows):
        raise HTTPException(422, "Cada destinatário precisa ter um número e uma autorização válidos, sem repetição.")
    campaign = Campaign(workspace_id=workspace_id, channel_account_id=channel.id, created_by_id=actor.id,
                        name=body.name, template=body.template.model_dump(mode="json"),
                        approved_message=approved_message, recipient_count=len(rows))
    db.add(campaign)
    await db.flush()
    for conversation, _, permission in rows:
        db.add(CampaignTarget(campaign_id=campaign.id, conversation_id=conversation.id, number=permission.number,
                              permission_revision=permission.revision))
    _audit(db, actor.id, workspace_id, campaign.id, "whatsapp_campaign_drafted")
    return _campaign_out(campaign)


@router.get("/{campaign_id}")
async def campaign_details(workspace_id: UUID, campaign_id: UUID, db: DB, actor: Manager):
    campaign = await _draft(db, workspace_id, campaign_id)
    rows = (await db.execute(select(CampaignTarget, Contact.name, Message.metadata_).join(Conversation, and_(
        Conversation.id == CampaignTarget.conversation_id, Conversation.workspace_id == workspace_id,
        Conversation.channel_account_id == campaign.channel_account_id,
    )).join(Contact, and_(
        Contact.id == Conversation.contact_id, Contact.workspace_id == workspace_id,
    )).outerjoin(Message, and_(
        Message.id == CampaignTarget.message_id, Message.workspace_id == workspace_id,
        Message.conversation_id == Conversation.id,
    )).where(CampaignTarget.campaign_id == campaign.id, Conversation.is_private.is_(False))
      .order_by(Contact.name, CampaignTarget.id))).all()
    return {**_campaign_out(campaign), "template_name": campaign.template["name"],
            "approved_message": campaign.approved_message, "recipients": [{
        "id": target.id, "name": _display_contact(name), "last_four": target.number[-4:],
        "status": (metadata or {}).get("delivery_status") or ("cancelled" if campaign.status == "cancelled" else "draft"),
        "error": (metadata or {}).get("delivery_status_error"),
    } for target, name, metadata in rows]}


@router.post("/{campaign_id}/launch")
async def launch_campaign(workspace_id: UUID, campaign_id: UUID, body: LaunchInput, db: DB, actor: Manager):
    campaign = await _draft(db, workspace_id, campaign_id, lock=True)
    if campaign.status == "queued":
        return _campaign_out(campaign)
    if campaign.status != "draft":
        raise HTTPException(409, "Esta campanha já foi cancelada.")
    channel = await _channel(db, workspace_id, campaign.channel_account_id)
    targets = list(await db.scalars(select(CampaignTarget).where(CampaignTarget.campaign_id == campaign.id)
                                    .order_by(CampaignTarget.id)))
    peers = (await db.execute(eligible_protocols(workspace_id, channel.id).where(
        Conversation.id.in_([row.conversation_id for row in targets]), CampaignPermission.granted.is_(True),
    ))).all()
    by_protocol = {conversation.id: (conversation, permission) for conversation, _, permission in peers}
    if len(targets) != campaign.recipient_count or any(
        row.conversation_id not in by_protocol or (row.number, row.permission_revision) != (
            by_protocol[row.conversation_id][1].number, by_protocol[row.conversation_id][1].revision,
        ) for row in targets
    ):
        raise HTTPException(409, "A autorização de um destinatário mudou. Revise a lista e crie um rascunho atualizado.")
    request = WhatsAppTemplateRequest.model_validate(campaign.template)
    prepared = await prepare_template(db, channel, request, campaign=True)
    if prepared[1] != campaign.approved_message:
        raise HTTPException(409, "O texto do modelo mudou na Meta. Confira a nova versão e crie outro rascunho.")
    now = int(datetime.now(timezone.utc).timestamp())
    for index, target in enumerate(targets):
        conversation, _ = by_protocol[target.conversation_id]
        message = await queue_message(
            db, channel, conversation, actor.id, SendMessageRequest(template=request),
            key=f"campaign:{campaign.id}:{target.id}", prepared_template=prepared,
            automation={"recipient": target.number, "window_until": now + MAX_DAYS * 86_400,
                        "campaign_id": str(campaign.id), "not_before": now + index * 12},
        )
        target.message_id = message.id
    campaign.status = "queued"
    _audit(db, actor.id, workspace_id, campaign.id, "whatsapp_campaign_queued")
    return _campaign_out(campaign)


@router.post("/{campaign_id}/cancel")
async def cancel_campaign(workspace_id: UUID, campaign_id: UUID, db: DB, actor: Manager):
    campaign = await _draft(db, workspace_id, campaign_id, lock=True)
    if campaign.status != "cancelled":
        campaign.status = "cancelled"
        _audit(db, actor.id, workspace_id, campaign.id, "whatsapp_campaign_cancelled")
    return _campaign_out(campaign)

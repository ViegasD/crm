"""Issue and manage explicit identity challenges in an authorized workspace."""

from datetime import datetime, timezone
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.dependencies import require_roles
from app.models.channel import ChannelAccount
from app.models.contact import Contact
from app.models.contact_identity import ContactIdentityLink
from app.models.conversation import Conversation
from app.models.enums import ConversationStatus
from app.models.workspace import User
from app.services import contact_identity as identities


router = APIRouter(prefix="/workspaces/{workspace_id}/conversations/{conversation_id}/identity-links", tags=["identity-links"])
DB = Annotated[AsyncSession, Depends(get_db)]
Manager = Annotated[User, Depends(require_roles("admin", "supervisor"))]


class Target(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target_conversation_id: UUID


def _describe(link, contact_id, peers):
    origin_is_left = link.left_contact_id == contact_id
    other = peers[link.right_thread_id if origin_is_left else link.left_thread_id]
    state = "verified" if link.verified_at else "expired" if link.expires_at <= datetime.now(timezone.utc) else "pending"
    return {
        "id": link.id, "target_name": other.name, "target_channel": other.channel_type, "target_thread_id": other.thread_id,
        "status": state, "source_confirmed": bool(link.left_proof_id if origin_is_left else link.right_proof_id),
        "target_confirmed": bool(link.right_proof_id if origin_is_left else link.left_proof_id),
        "expires_at": link.expires_at,
    }


async def _source(db, workspace_id, conversation_id):
    peers = await identities.peers_in_threads(db, workspace_id, [conversation_id])
    if conversation_id not in peers:
        raise HTTPException(404, "Esta conversa não está disponível para vincular canais.")
    return peers[conversation_id]


@router.get("")
async def list_links(workspace_id: UUID, conversation_id: UUID, response: Response, db: DB, actor: Manager):
    source = await _source(db, workspace_id, conversation_id)
    response.headers["Cache-Control"] = "no-store"
    links = (await db.scalars(select(ContactIdentityLink).where(
        identities.scope(workspace_id, source.contact_id), ContactIdentityLink.revoked_at.is_(None),
    ).order_by(ContactIdentityLink.created_at.desc()).limit(30))).all()
    ids = {thread for link in links for thread in (link.left_thread_id, link.right_thread_id)}
    peers = await identities.peers_in_threads(db, workspace_id, ids) if ids else {}
    return [_describe(link, source.contact_id, peers) for link in links if identities.link_sides_match(link, peers)]


@router.get("/candidates")
async def candidates(workspace_id: UUID, conversation_id: UUID, response: Response, db: DB, actor: Manager,
                     query: Annotated[str, Query(min_length=2, max_length=100)]):
    source = await _source(db, workspace_id, conversation_id)
    response.headers["Cache-Control"] = "no-store"
    pattern = query.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    if len(query.strip()) < 2:
        return []
    rows = (await db.execute(identities.active_endpoints(workspace_id).where(
        Contact.id != source.contact_id, Contact.name.ilike("%" + pattern + "%", escape="\\"),
        Conversation.status != ConversationStatus.resolved, ChannelAccount.channel_type != source.channel_type,
    ).order_by(Conversation.updated_at.desc(), Conversation.id).limit(40))).all()
    results = []
    for row in rows:
        peer = await identities.endpoint(db, *row)
        if peer:
            results.append({
                "conversation_id": peer.thread_id, "name": peer.name, "channel": peer.channel_type,
                "channel_name": row[2].display_name,
            })
    return results[:20]


@router.post("", status_code=201)
async def create_link(workspace_id: UUID, conversation_id: UUID, body: Target, response: Response, db: DB, actor: Manager):
    ids = {conversation_id, body.target_conversation_id}
    peers = await identities.peers_in_threads(db, workspace_id, ids)
    left, right = peers.get(conversation_id), peers.get(body.target_conversation_id)
    if (not left or not right or left.contact_id == right.contact_id or left.channel_type == right.channel_type):
        raise HTTPException(422, "Escolha dois canais diferentes com conversas individuais válidas.")
    open_threads = (await db.scalars(select(Conversation.id).where(
        Conversation.workspace_id == workspace_id, Conversation.id.in_(ids),
        Conversation.status != ConversationStatus.resolved,
    ))).all()
    if len(open_threads) != 2:
        raise HTTPException(409, "Reabra os dois atendimentos antes de iniciar a confirmação.")
    link, command = await identities.begin_link(db, workspace_id, left, right, actor.id)
    current_peers = await identities.peers_in_threads(db, workspace_id, [link.left_thread_id, link.right_thread_id])
    if not identities.link_sides_match(link, current_peers):
        raise HTTPException(409, "Um atendimento mudou durante a confirmação. Tente novamente.")
    response.headers["Cache-Control"] = "no-store"
    return {**_describe(link, left.contact_id, current_peers), "command": command}


@router.delete("/{link_id}", status_code=204)
async def revoke_link(workspace_id: UUID, conversation_id: UUID, link_id: UUID, db: DB, actor: Manager):
    source = await _source(db, workspace_id, conversation_id)
    link = await db.scalar(select(ContactIdentityLink).where(
        identities.scope(workspace_id, source.contact_id), ContactIdentityLink.id == link_id,
    ).with_for_update())
    if not link:
        raise HTTPException(404, "Vínculo não encontrado neste atendimento.")
    if link.revoked_at is None:
        link.revoked_at = datetime.now(timezone.utc)
        identities.audit(db, link, "link_revoked", actor.id)

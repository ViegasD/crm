"""Proof of control over two exact, independently authenticated channel identities."""

from base64 import b32encode
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import re
from secrets import token_bytes
from uuid import UUID

from sqlalchemy import and_, or_, select, text, update

from app.models.audit import SecurityAuditLog
from app.models.channel import ChannelAccount
from app.models.contact import Contact, ContactPhone
from app.models.contact_identity import ContactIdentityLink
from app.models.conversation import Conversation
from app.models.enums import ChannelAccountStatus, ChannelType, ContactStatus
from app.models.privacy import PrivacySubject


COMMAND = re.compile(r"VINCULAR ([A-Z2-7]{20})", re.IGNORECASE | re.ASCII)
TERMINAL_TEXT = "Código de vínculo de canais recebido."
CHANNELS = {ChannelType.whatsapp, ChannelType.telegram, ChannelType.facebook, ChannelType.instagram}
REMOTE_ID = re.compile(r"[0-9]{1,64}", re.ASCII)


@dataclass(frozen=True)
class IdentityPeer:
    thread_id: UUID
    contact_id: UUID
    name: str
    channel_type: ChannelType
    remote_id: str
    binding: str


def digest(code: str) -> str:
    return sha256(code.encode("utf-8")).hexdigest()


def confirmation_code(body: str | None) -> str | None:
    match = COMMAND.fullmatch(body.strip()) if isinstance(body, str) else None
    return match[1].upper() if match else None


def active_endpoints(workspace_id: UUID):
    withheld = select(PrivacySubject.contact_id).where(
        PrivacySubject.workspace_id == workspace_id, PrivacySubject.contact_id == Contact.id,
        or_(PrivacySubject.consent == "withdrawn", PrivacySubject.anonymized_at.is_not(None)),
    ).exists()
    return select(Conversation, Contact, ChannelAccount).join(Contact, and_(
        Contact.id == Conversation.contact_id, Contact.workspace_id == Conversation.workspace_id,
    )).join(ChannelAccount, and_(
        ChannelAccount.id == Conversation.channel_account_id,
        ChannelAccount.workspace_id == Conversation.workspace_id,
    )).where(
        Conversation.workspace_id == workspace_id, Conversation.is_private.is_(False),
        Conversation.channel_meta["is_group"].astext.is_distinct_from("true"),
        Contact.status != ContactStatus.blocked, ChannelAccount.enabled.is_(True),
        ChannelAccount.status == ChannelAccountStatus.active, ChannelAccount.channel_type.in_(CHANNELS), ~withheld,
    )


async def endpoint(db, thread, contact, channel) -> IdentityPeer | None:
    metadata = thread.channel_meta or {}
    if metadata.get("is_group") or metadata.get("group_jid"):
        return None
    identity = contact.integration_id or ""
    match channel.channel_type:
        case ChannelType.whatsapp:
            from app.services.shared_whatsapp import enrolled, inbound_peer

            if not enrolled(channel) or not channel.phone_number_id:
                return None
            remote, _ = inbound_peer(thread)
            account_id = channel.phone_number_id
            if not remote or not await db.scalar(select(ContactPhone.id).where(
                ContactPhone.workspace_id == contact.workspace_id, ContactPhone.contact_id == contact.id,
                ContactPhone.phone == remote,
            ).limit(1)):
                return None
        case ChannelType.telegram:
            prefix = f"telegram:{channel.id}:"
            remote = identity[len(prefix):] if identity.startswith(prefix) else None
            account_id = channel.external_account_id
        case ChannelType.instagram | ChannelType.facebook:
            remote = metadata.get("meta_social_source_id")
            account_id = channel.external_account_id
            if metadata.get("meta_social_mode") != "direct" or identity != f"meta-social:{channel.id}:direct:{remote}":
                return None
        case _:
            return None
    if not account_id or not isinstance(remote, str) or not REMOTE_ID.fullmatch(remote):
        return None
    snapshot = f"{channel.channel_type.value}:{channel.id}:{account_id}:{remote}"
    return IdentityPeer(thread.id, contact.id, contact.name, channel.channel_type, remote, digest(snapshot))


async def peers_in_threads(db, workspace_id, thread_ids):
    rows = (await db.execute(active_endpoints(workspace_id).where(Conversation.id.in_(thread_ids)))).all()
    peers = {}
    for row in rows:
        if peer := await endpoint(db, *row):
            peers[peer.thread_id] = peer
    return peers


def link_sides_match(link, peers):
    left, right = peers.get(link.left_thread_id), peers.get(link.right_thread_id)
    return bool(left and right
        and (left.contact_id, left.binding) == (link.left_contact_id, link.left_binding)
        and (right.contact_id, right.binding) == (link.right_contact_id, link.right_binding))


def scope(workspace_id, contact_id):
    return (ContactIdentityLink.workspace_id == workspace_id) & or_(
        ContactIdentityLink.left_contact_id == contact_id, ContactIdentityLink.right_contact_id == contact_id,
    )


def audit(db, link, action, actor_id=None):
    db.add(SecurityAuditLog(
        workspace_id=link.workspace_id, user_id=actor_id, action=f"identity.{action}",
        target_type="contact_identity_link", target_id=link.id,
        new_value={"left_thread_id": str(link.left_thread_id), "right_thread_id": str(link.right_thread_id)},
    ))


async def begin_link(db, workspace_id, first: IdentityPeer, second: IdentityPeer, actor_id):
    left, right = sorted([first, second], key=lambda peer: peer.contact_id)
    # Serialize issue/reissue for the same pair.
    await db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:pair, 0))"),
                     {"pair": f"crm-identity:{workspace_id}:{left.contact_id}:{right.contact_id}"})
    now = datetime.now(timezone.utc)
    previous = await db.scalar(select(ContactIdentityLink).where(
        ContactIdentityLink.workspace_id == workspace_id,
        ContactIdentityLink.left_contact_id == left.contact_id, ContactIdentityLink.right_contact_id == right.contact_id,
        ContactIdentityLink.revoked_at.is_(None),
    ).order_by(ContactIdentityLink.created_at.desc()).limit(1).with_for_update())
    if previous and previous.verified_at:
        peers = await peers_in_threads(db, workspace_id, [previous.left_thread_id, previous.right_thread_id])
        if link_sides_match(previous, peers):
            return previous, None
    if previous:
        previous.revoked_at = now
    code = b32encode(token_bytes(12)).decode("ascii").rstrip("=")
    link = ContactIdentityLink(
        workspace_id=workspace_id, left_contact_id=left.contact_id, right_contact_id=right.contact_id,
        left_thread_id=left.thread_id, right_thread_id=right.thread_id,
        left_binding=left.binding, right_binding=right.binding,
        challenge_hash=digest(code), expires_at=now + timedelta(minutes=20),
    )
    db.add(link)
    await db.flush()
    audit(db, link, "challenge_created", actor_id)
    return link, "VINCULAR " + code


async def accept_proof(db, conversation, remote_id: str, message, code: str):
    now = datetime.now(timezone.utc)
    link = await db.scalar(select(ContactIdentityLink).where(
        ContactIdentityLink.workspace_id == conversation.workspace_id,
        ContactIdentityLink.challenge_hash == digest(code),
        ContactIdentityLink.revoked_at.is_(None), ContactIdentityLink.verified_at.is_(None),
        ContactIdentityLink.expires_at > now,
        or_(ContactIdentityLink.left_thread_id == conversation.id, ContactIdentityLink.right_thread_id == conversation.id),
    ).with_for_update())
    if link is None:
        return
    peers = await peers_in_threads(db, conversation.workspace_id, [link.left_thread_id, link.right_thread_id])
    if not link_sides_match(link, peers) or peers[conversation.id].remote_id != remote_id:
        return
    if link.left_thread_id == conversation.id:
        link.left_proof_id = link.left_proof_id or message.id
    else:
        link.right_proof_id = link.right_proof_id or message.id
    if link.left_proof_id and link.right_proof_id:
        link.verified_at = now
        audit(db, link, "link_verified")


async def verified_contacts(db, workspace_id, contact_id):
    seen, frontier = {contact_id}, {contact_id}
    while frontier:
        links = (await db.scalars(select(ContactIdentityLink).where(
            ContactIdentityLink.workspace_id == workspace_id,
            ContactIdentityLink.revoked_at.is_(None), ContactIdentityLink.verified_at.is_not(None),
            or_(ContactIdentityLink.left_contact_id.in_(frontier), ContactIdentityLink.right_contact_id.in_(frontier)),
        ))).all()
        if not links:
            break
        threads = {thread_id for link in links for thread_id in (link.left_thread_id, link.right_thread_id)}
        peers = await peers_in_threads(db, workspace_id, threads)
        reachable = {contact for link in links if link_sides_match(link, peers)
                     for contact in (link.left_contact_id, link.right_contact_id)}
        frontier = reachable - seen
        seen.update(frontier)
    return seen


async def revoke_for_contact(db, workspace_id, contact_id):
    await db.execute(update(ContactIdentityLink).where(
        scope(workspace_id, contact_id), ContactIdentityLink.revoked_at.is_(None),
    ).values(revoked_at=datetime.now(timezone.utc)))

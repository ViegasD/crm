"""Persist anonymous customer messages and serve their local reply transcript."""

import asyncio
from base64 import urlsafe_b64encode
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from hmac import compare_digest, digest
import re
from secrets import token_urlsafe
from uuid import UUID, uuid5

from fastapi import HTTPException
from botocore.exceptions import BotoCoreError, ClientError
from sqlalchemy import and_, case, delete, func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.minio import get_minio_client, upload_file
from app.models.channel import ChannelAccount
from app.models.commercial import Lead, LeadStage
from app.models.contact import Contact, ContactCustomAttribute
from app.models.conversation import Conversation, ConversationEvent, Message
from app.models.enums import ChannelAccountStatus, ChannelType, ConvEventType, ConversationStatus, MessageOrigin, MessageType, SenderType
from app.models.webchat import WebchatRateBucket, WebchatSession, WebchatSite
from app.schemas.webchat import MESSAGE_LIMIT, PublicMessage, SessionCreate
from app.services.timeline_service import log_message_event, resolve_inbound_conversation


TOKEN_FORMAT = re.compile(r"[A-Za-z0-9_-]{43}", re.ASCII)
SESSION_TTL = timedelta(hours=24)
TRANSCRIPT_LIMIT = 100
UPLOAD_LIMIT = 5 * 1024 * 1024
AGENT_FILE_HASH = "webchat_agent_file_hash"
LEAD_SOURCE = "Formulário do webchat"
CAPTURE_ATTRIBUTES = {field: f"webchat_lead_unverified_{field}" for field in ("email", "phone")}
UPLOAD_FORMATS = {
    "image/jpeg": ("jpg", MessageType.image, b"\xff\xd8\xff"),
    "image/png": ("png", MessageType.image, b"\x89PNG\r\n\x1a\n"),
    "application/pdf": ("pdf", MessageType.file, b"%PDF-"),
}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _digest(value: str) -> str:
    return sha256(value.encode("utf-8")).hexdigest()


def unavailable():
    return HTTPException(404, "Chat ou sessão indisponível.")


def _available_sites():
    return select(WebchatSite, ChannelAccount).join(ChannelAccount, and_(
        ChannelAccount.id == WebchatSite.channel_account_id,
        ChannelAccount.workspace_id == WebchatSite.workspace_id,
    )).where(
        WebchatSite.active.is_(True),
        ChannelAccount.channel_type == ChannelType.live_chat,
        ChannelAccount.status == ChannelAccountStatus.active,
        ChannelAccount.enabled.is_(True),
    )


async def get_public_site(db: AsyncSession, site_id: UUID, *, lock=False):
    statement = _available_sites().where(WebchatSite.id == site_id)
    if lock:
        statement = statement.with_for_update(read=True, of=WebchatSite)
    row = (await db.execute(statement)).one_or_none()
    if row is None:
        raise unavailable()
    return row


async def active_lead_stage(db, workspace_id, stage_id, *, lock=False):
    if stage_id is None:
        return None
    query = select(LeadStage).where(
        LeadStage.workspace_id == workspace_id, LeadStage.id == stage_id, LeadStage.active.is_(True),
    )
    if lock:
        query = query.with_for_update(read=True)
    return await db.scalar(query)


async def capture_configuration(db, workspace_id, capture):
    if capture is None:
        return {"lead_stage_id": None, "lead_capture_fields": []}
    if await active_lead_stage(db, workspace_id, capture.stage_id, lock=True) is None:
        raise HTTPException(422, "Selecione uma etapa comercial ativa deste espaço de trabalho.")
    return {"lead_stage_id": capture.stage_id, "lead_capture_fields": capture.fields}


def _active_sessions():
    from app.services.webchat_continuity import session_allowed

    return _available_sites().add_columns(WebchatSession, Conversation).join(
        WebchatSession, WebchatSession.site_id == WebchatSite.id,
    ).join(Conversation, and_(
        Conversation.id == WebchatSession.conversation_id,
        Conversation.channel_account_id == ChannelAccount.id,
        Conversation.workspace_id == WebchatSite.workspace_id,
        Conversation.contact_id == WebchatSession.contact_id,
    )).join(Contact, and_(
        Contact.id == WebchatSession.contact_id,
        Contact.workspace_id == WebchatSite.workspace_id,
    )).where(WebchatSession.expires_at > _now(), session_allowed())


async def resume_session(db: AsyncSession, site_id: UUID, authorization: str, *, lock=False):
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not TOKEN_FORMAT.fullmatch(token):
        raise unavailable()
    statement = _active_sessions().where(WebchatSite.id == site_id, WebchatSession.token_hash == _digest(token))
    if lock:
        conversation_id = await db.scalar(statement.with_only_columns(Conversation.id).with_for_update(of=Conversation))
        if conversation_id is None:
            raise unavailable()
        # A device transfer can rotate the bearer while this write waits for the conversation.
        statement = statement.where(Conversation.id == conversation_id, WebchatSession.expires_at > _now())
    row = (await db.execute(statement)).one_or_none()
    if row is None:
        raise unavailable()
    return row[2], row[3]


async def enforce_rate(db: AsyncSession, site_id: UUID, scope: str, limit: int):
    now = _now()
    key = _digest(scope)
    bucket = WebchatRateBucket
    expired = bucket.expires_at <= now
    expires_at = now.replace(second=0, microsecond=0) + timedelta(minutes=1)
    statement = insert(bucket).values(site_id=site_id, key=key, expires_at=expires_at, hits=1)
    statement = statement.on_conflict_do_update(
        index_elements=[bucket.site_id, bucket.key],
        set_={
            "expires_at": case((expired, expires_at), else_=bucket.expires_at),
            "hits": case((expired, 1), else_=bucket.hits + 1),
        },
        where=or_(expired, bucket.hits < limit),
    ).returning(bucket.hits)
    if await db.scalar(statement) is None:
        raise HTTPException(429, "Muitas solicitações. Aguarde um minuto.", headers={"Retry-After": "60"})


def public_message(message: Message) -> PublicMessage:
    files = message.attachments or []
    return PublicMessage(
        id=message.id, direction="visitor" if message.sender_type == SenderType.contact else "agent",
        content=message.content, created_at=message.created_at,
        attachment_name=files[0].get("name") if files else None,
        attachment_downloadable=bool(files and (message.metadata_ or {}).get(AGENT_FILE_HASH)),
    )


async def _store_customer_message(db, session, conversation, content, message_id):
    message = Message(
        id=message_id, workspace_id=conversation.workspace_id, conversation_id=conversation.id,
        sender_type=SenderType.contact, sender_id=session.contact_id, origin=MessageOrigin.customer,
        type=MessageType.text, content=content, attachments=[], metadata_={"webchat_session_id": str(session.id)},
    )
    db.add(message)
    conversation.unread_agent_count += 1
    await log_message_event(
        db, workspace_id=conversation.workspace_id, conversation_id=conversation.id,
        direction="inbound", message_id=message.id, actor_type="contact",
    )
    await db.flush()
    return message


def _opening_credentials(site_id: UUID, body: SessionCreate):
    if body.opening_key is None:
        return token_urlsafe(32), None
    key = body.opening_key.encode("ascii")
    raw_token = digest(key, f"webchat:opening:{site_id}".encode("ascii"), "sha256")
    payload = body.model_dump_json(exclude={"opening_key"}).encode("utf-8")
    return urlsafe_b64encode(raw_token).decode("ascii").rstrip("="), digest(key, payload, "sha256").hex()


async def _create_opening_lead(db, conversation, stage, details):
    lead = Lead(workspace_id=conversation.workspace_id, conversation_id=conversation.id,
                stage_id=stage.id, source=LEAD_SOURCE)
    db.add(lead)
    conversation.channel_meta = {**(conversation.channel_meta or {}), "webchat_lead_capture": True}
    # Custom attributes participate in existing contact privacy workflows without providing routing identifiers.
    db.add_all(ContactCustomAttribute(
        workspace_id=conversation.workspace_id, contact_id=conversation.contact_id,
        key=f"{CAPTURE_ATTRIBUTES[field]}:{conversation.id}", value=value,
    ) for field, value in details.items())
    await db.flush()
    db.add(ConversationEvent(
        workspace_id=conversation.workspace_id, conversation_id=conversation.id,
        type=ConvEventType.lead_state_changed, actor_type="system",
        payload={"lead_id": str(lead.id), "previous": None, "current": {
            "stage_id": str(stage.id), "stage_name": stage.name, "outcome": lead.outcome,
        }},
    ))


async def read_lead_capture(db, conversation):
    attributes = ContactCustomAttribute
    keys = {f"{name}:{conversation.id}": field for field, name in CAPTURE_ATTRIBUTES.items()}
    rows = (await db.execute(select(attributes.key, attributes.value).where(
        attributes.workspace_id == conversation.workspace_id, attributes.contact_id == conversation.contact_id,
        attributes.key.in_(keys), attributes.value.is_not(None),
        select(Lead.id).where(
            Lead.workspace_id == conversation.workspace_id, Lead.conversation_id == conversation.id,
        ).exists(),
        select(WebchatSession.id).join(WebchatSite).where(
            WebchatSite.workspace_id == conversation.workspace_id,
            WebchatSession.conversation_id == conversation.id, WebchatSession.contact_id == conversation.contact_id,
        ).exists(),
    ))).all()
    return {keys[key]: value for key, value in rows}


async def create_session(db: AsyncSession, site_id: UUID, body: SessionCreate, remote_host: str):
    site, channel = await get_public_site(db, site_id, lock=True)
    # The transactional per-site rate bucket also serializes simultaneous openings and retries.
    await enforce_rate(db, site.id, "start:site", 120)
    token, fingerprint = _opening_credentials(site_id, body)
    if fingerprint is not None:
        existing = await db.scalar(select(WebchatSession).where(
            WebchatSession.site_id == site_id, WebchatSession.token_hash == _digest(token),
        ))
        if existing is not None:
            if not compare_digest(existing.opening_fingerprint or "", fingerprint):
                raise HTTPException(409, "Os dados desta abertura foram alterados.")
            session, conversation = await resume_session(db, site_id, f"Bearer {token}")
            message = await db.get(Message, uuid5(session.id, "first"))
            if message is None:
                raise unavailable()
            return session, conversation, message, token, False
    await enforce_rate(db, site.id, f"start:remote:{remote_host}", 30)
    await db.execute(delete(WebchatRateBucket).where(
        WebchatRateBucket.site_id == site_id, WebchatRateBucket.expires_at < _now() - timedelta(days=1),
    ))
    stage = None
    details = {}
    if body.lead_capture is not None:
        details = body.lead_capture.model_dump(exclude={"consent"}, exclude_none=True)
        stage = await active_lead_stage(db, site.workspace_id, site.lead_stage_id, lock=True)
        if stage is None or not details.keys() <= set(site.lead_capture_fields):
            raise HTTPException(422, "Os campos de contato deste chat mudaram. Revise o formulário.")
    # Display names are labels. Only the anonymous bearer can resume this contact's chat.
    contact = Contact(workspace_id=site.workspace_id, name=body.name or "Visitante do chat")
    db.add(contact)
    await db.flush()
    resolution = await resolve_inbound_conversation(
        db, workspace_id=site.workspace_id, contact_id=contact.id,
        channel_account_id=channel.id, sector_id_hint=channel.sector_id,
    )
    conversation = resolution.conversation
    session = WebchatSession(
        site_id=site.id, conversation_id=conversation.id, contact_id=contact.id,
        token_hash=_digest(token), opening_fingerprint=fingerprint, expires_at=_now() + SESSION_TTL,
    )
    db.add(session)
    await db.flush()
    message = await _store_customer_message(db, session, conversation, body.content, uuid5(session.id, "first"))
    if stage is not None:
        await _create_opening_lead(db, conversation, stage, details)
    return session, conversation, message, token, True


async def receive_customer_message(db, site_id, authorization, client_message_id, content):
    session, conversation = await resume_session(db, site_id, authorization, lock=True)
    await enforce_rate(db, site_id, f"message:{session.id}", 20)
    message_id = uuid5(session.id, str(client_message_id))
    existing = await db.get(Message, message_id)
    if existing is not None:
        if (existing.workspace_id, existing.conversation_id, existing.sender_id, existing.content) != (
            conversation.workspace_id, conversation.id, session.contact_id, content,
        ):
            raise HTTPException(409, "Identificador de mensagem já utilizado.")
        return conversation, existing, False
    if conversation.status == ConversationStatus.resolved:
        raise HTTPException(409, "Conversa encerrada. Inicie um novo atendimento.")
    message = await _store_customer_message(db, session, conversation, content, message_id)
    return conversation, message, True


async def receive_customer_file(db, site_id, authorization, client_message_id, mime, filename, content,
                                *, document_request_id=None):
    from app.services import document_requests
    from app.services.webchat_continuity import _pin_contact

    if document_request_id:
        _, source = await resume_session(db, site_id, authorization)
        if not await _pin_contact(db, source.workspace_id, source.contact_id):
            raise unavailable()
    session, conversation = await resume_session(db, site_id, authorization, lock=True)
    request_identity = str(document_request_id) if document_request_id else None
    format = UPLOAD_FORMATS.get(mime)
    if not format or not content.startswith(format[2]):
        raise HTTPException(415, "Use arquivos PDF, PNG ou JPEG.")
    extension, message_type, _ = format
    safe_name = filename.replace("\\", "/").rsplit("/", 1)[-1].strip()
    if (not safe_name or len(safe_name.encode("utf-8")) > 200
            or any(ord(character) < 32 for character in safe_name)):
        raise HTTPException(422, "Informe um nome de arquivo válido.")
    fingerprint = sha256(content).hexdigest()
    message_id = uuid5(session.id, str(client_message_id))
    existing = await db.get(Message, message_id)
    if existing:
        if (existing.workspace_id, existing.conversation_id, existing.sender_id) == (
            conversation.workspace_id, conversation.id, session.contact_id,
        ) and (existing.metadata_ or {}).get("webchat_file_hash") == fingerprint and (
            existing.metadata_.get("document_request_id") == request_identity
        ):
            return conversation, existing, False
        raise HTTPException(409, "Identificador de mensagem já utilizado.")
    if conversation.status == ConversationStatus.resolved:
        raise HTTPException(409, "Conversa encerrada. Inicie outro atendimento.")
    requested = await document_requests.lock_request(db, session, conversation, document_request_id) if document_request_id else None
    count = await db.scalar(select(func.count()).select_from(Message).where(
        Message.conversation_id == conversation.id, Message.workspace_id == conversation.workspace_id,
        Message.metadata_["webchat_file_hash"].as_string().is_not(None),
    ))
    if count >= 20:
        raise HTTPException(429, "O limite de anexos deste atendimento foi atingido.")
    await enforce_rate(db, site_id, f"files:{session.id}", 3)
    await enforce_rate(db, site_id, "files:site", 20)
    key = f"{conversation.workspace_id}/{message_id}/0-webchat.{extension}"
    try:
        await asyncio.to_thread(upload_file, settings.minio_bucket, key, content, mime, download=True)
    except (BotoCoreError, ClientError, OSError):
        raise HTTPException(503, "O armazenamento está indisponível. Tente novamente.") from None
    message = Message(id=message_id, workspace_id=conversation.workspace_id, conversation_id=conversation.id,
                      sender_type=SenderType.contact, sender_id=conversation.contact_id, origin=MessageOrigin.customer,
                      type=message_type, content=None, attachments=[{
                          "key": key, "bucket": settings.minio_bucket, "name": safe_name,
                          "mimeType": mime, "sizeBytes": len(content), "ready": True, "type": message_type.value,
                      }], metadata_={"webchat_session_id": str(session.id), "webchat_file_hash": fingerprint,
                                     **({"document_request_id": request_identity} if requested else {})})
    db.add(message)
    conversation.unread_agent_count += 1
    await db.flush()
    if requested:
        document_requests.received(db, requested, message)
    await log_message_event(db, workspace_id=conversation.workspace_id, conversation_id=conversation.id,
                            direction="inbound", message_id=message_id, actor_type="contact")
    return conversation, message, True


async def get_transcript(db, site_id, authorization):
    session, conversation = await resume_session(db, site_id, authorization)
    await enforce_rate(db, site_id, f"read:{session.id}", 30)
    rows = await db.scalars(select(Message).where(
        Message.workspace_id == conversation.workspace_id,
        Message.conversation_id == conversation.id,
        or_(
            and_(Message.type == MessageType.text, Message.content.is_not(None)),
            and_(Message.type.in_((MessageType.image, MessageType.file)), or_(
                and_(Message.sender_type == SenderType.contact,
                     Message.metadata_["webchat_file_hash"].as_string().is_not(None)),
                and_(Message.sender_type == SenderType.agent,
                     Message.metadata_[AGENT_FILE_HASH].as_string().is_not(None)),
            )),
        ),
        Message.metadata_["webchat_session_id"].as_string() == str(session.id),
        or_(
            and_(Message.sender_type == SenderType.contact, Message.origin == MessageOrigin.customer,
                 Message.sender_id == session.contact_id),
            and_(Message.sender_type == SenderType.agent, Message.origin == MessageOrigin.crm_agent),
        ),
    ).order_by(Message.created_at.desc(), Message.id.desc()).limit(TRANSCRIPT_LIMIT))
    return [public_message(message) for message in reversed(rows.all())], conversation.status == ConversationStatus.resolved


def _agent_upload_name(workspace_id: UUID, key: str) -> str:
    try:
        if not isinstance(key, str) or len(key) > 400:
            raise ValueError
        workspace, prefix, upload_id, filename = key.split("/")
        if (workspace != str(workspace_id) or prefix != "uploads" or str(UUID(upload_id)) != upload_id
                or filename in {"", ".", ".."} or "\\" in filename or not filename.isprintable()
                or len(filename.encode("utf-8")) > 255):
            raise ValueError
    except ValueError:
        raise HTTPException(422, "Selecione um arquivo enviado por este CRM neste espaço de trabalho.") from None
    return filename


def _read_agent_upload(key: str) -> tuple[str, bytes]:
    try:
        stored = get_minio_client().get_object(Bucket=settings.minio_bucket, Key=key)
        stream = stored["Body"]
        try:
            mime = stored.get("ContentType", "").split(";", 1)[0].strip().lower()
            if mime not in UPLOAD_FORMATS:
                raise HTTPException(415, "Use arquivos PDF, PNG ou JPEG.")
            length = stored.get("ContentLength")
            if type(length) is not int or not 0 < length <= UPLOAD_LIMIT:
                raise HTTPException(413, "Envie um arquivo de até 5 MB.")
            content = stream.read(length + 1)
        finally:
            stream.close()
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") in {"404", "NoSuchKey", "NotFound"}:
            raise HTTPException(404, "Anexo indisponível.") from None
        raise HTTPException(503, "Não foi possível ler o arquivo armazenado.") from None
    except (BotoCoreError, OSError, KeyError):
        raise HTTPException(503, "Não foi possível ler o arquivo armazenado.") from None
    if len(content) != length or not content.startswith(UPLOAD_FORMATS[mime][2]):
        raise HTTPException(415, "O conteúdo do arquivo precisa ser PDF, PNG ou JPEG.")
    return mime, content


async def _load_agent_upload(key: str) -> tuple[str, bytes]:
    try:
        return await asyncio.wait_for(asyncio.to_thread(_read_agent_upload, key), timeout=12)
    except TimeoutError:
        raise HTTPException(504, "O armazenamento demorou para responder.") from None


async def download_agent_attachment(db: AsyncSession, site_id: UUID, authorization: str, message_id: UUID):
    session, conversation = await resume_session(db, site_id, authorization)
    if conversation.status == ConversationStatus.resolved:
        raise unavailable()
    message = await db.scalar(select(Message).where(
        Message.id == message_id, Message.workspace_id == conversation.workspace_id,
        Message.conversation_id == conversation.id, Message.sender_type == SenderType.agent,
        Message.origin == MessageOrigin.crm_agent, Message.type.in_((MessageType.image, MessageType.file)),
        Message.metadata_["webchat_session_id"].as_string() == str(session.id),
        Message.metadata_[AGENT_FILE_HASH].as_string().is_not(None),
    ))
    if message is None or len(message.attachments or []) != 1:
        raise unavailable()
    attachment = message.attachments[0]
    key = attachment.get("key")
    filename = _agent_upload_name(conversation.workspace_id, key)
    fingerprint = message.metadata_[AGENT_FILE_HASH]
    await enforce_rate(db, site_id, f"download:{session.id}", 12)
    await enforce_rate(db, site_id, "download:site", 60)
    await db.commit()
    mime, content = await _load_agent_upload(key)
    if mime != attachment.get("mimeType") or sha256(content).hexdigest() != fingerprint:
        raise unavailable()
    return filename, content


async def deliver_agent_message(db: AsyncSession, conversation: Conversation, message: Message) -> None:
    """Mark an authenticated agent's pending ORM message for this visitor's local transcript."""
    if (
        message.workspace_id != conversation.workspace_id or message.conversation_id != conversation.id
        or message.sender_type != SenderType.agent or message.origin != MessageOrigin.crm_agent
    ):
        raise HTTPException(422, "Mensagem inválida para esta sessão de chat.")
    files = message.attachments or []
    if files:
        if len(files) != 1 or message.type not in (MessageType.image, MessageType.file):
            raise HTTPException(422, "Envie um anexo PDF, PNG ou JPEG por mensagem.")
        if len(message.content or "") > MESSAGE_LIMIT:
            raise HTTPException(422, "Use até 2.000 caracteres na legenda.")
    elif (message.type != MessageType.text or not isinstance(message.content, str)
          or not message.content.strip() or len(message.content) > MESSAGE_LIMIT):
        raise HTTPException(422, "O chat aceita apenas mensagens de texto de até 2.000 caracteres.")
    with db.no_autoflush:
        row = (await db.execute(_active_sessions().where(
            Conversation.id == conversation.id,
            Conversation.workspace_id == conversation.workspace_id,
            Conversation.status != ConversationStatus.resolved,
        ))).one_or_none()
    if row is None:
        raise HTTPException(409, "A sessão de chat está indisponível ou encerrada.")
    metadata = {**(message.metadata_ or {}), "webchat_session_id": str(row[2].id)}
    if files:
        key = files[0].get("key")
        filename = _agent_upload_name(conversation.workspace_id, key)
        mime, content = await _load_agent_upload(key)
        if message.type != UPLOAD_FORMATS[mime][1]:
            raise HTTPException(415, "O tipo da mensagem precisa corresponder ao arquivo enviado.")
        message.attachments = [{
            "key": key, "bucket": settings.minio_bucket, "name": filename, "mimeType": mime,
            "sizeBytes": len(content), "ready": True, "type": message.type.value,
        }]
        metadata[AGENT_FILE_HASH] = sha256(content).hexdigest()
    message.metadata_ = metadata

"""Data subject request transitions and the bounded, first-party CRM data scope."""

from datetime import datetime, timezone
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import Uuid, column, delete, inspect, or_, select, table, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.audit import SecurityAuditLog
from app.models.campaign import Campaign, CampaignPermission, CampaignTarget
from app.models.catalog import MentionInbox
from app.models.contact import Contact, ContactCustomAttribute, ContactEmail, ContactPhone
from app.models.contact_identity import ContactIdentityLink
from app.models.conversation import Conversation, ConversationEvent, Message
from app.models.enums import ConversationStatus, MessageType, SenderType
from app.models.privacy import PrivacyRequest, PrivacySubject
from app.models.service_operations import ERP_SOURCE, ErpServiceLink, ServiceOperationEvent
from app.services import privacy_attachments, privacy_export, privacy_groups

CONTACT_DETAILS = (ContactPhone, ContactEmail, ContactCustomAttribute)
AUDIT_ACTIONS = {
    "privacy.request_created", "privacy.request_verified", "privacy.request_rejected",
    "privacy.export_downloaded", "privacy.subject_updated", "privacy.subject_anonymized",
    "privacy.attachments_removed", "privacy.group_messages_anonymized",
}
LIMITATIONS = [
    "O escopo abrange o cadastro e o atendimento individual no banco principal do CRM.",
    "Backups, eventos brutos, registros externos e cópias de provedores exigem revisão separada.",
    "As chaves operacionais e os identificadores de deduplicação podem permanecer.",
]
# These links are retained or scrubbed explicitly below. Other FK links require review.
RETAINED_REFERENCES = {
    "contacts": {"contact_phones", "contact_emails", "contact_custom_attributes", "conversations"},
    "conversations": {
        "messages", "conversation_events", "conversation_labels", "conversation_participants",
        "conversation_assignments", "conversation_snoozes", "conversation_locks", "mention_inbox",
    },
    "messages": {"message_identities", "mention_inbox"},
}
MAX_CONVERSATIONS = 100
MAX_MESSAGES = 2000


def missing(subject: str) -> HTTPException:
    return HTTPException(404, f"{subject} não encontrado neste workspace.")


def conflict(message: str) -> HTTPException:
    return HTTPException(409, message)


def now() -> datetime:
    return datetime.now(timezone.utc)


def record_audit(db, workspace_id, actor_id, action, target_type, target_id, details=None):
    # Keeping the audit row in the request transaction makes both writes atomic.
    db.add(SecurityAuditLog(
        workspace_id=workspace_id, user_id=actor_id, action=action, target_type=target_type,
        target_id=target_id, new_value=details,
    ))


async def get_contact(db: AsyncSession, workspace_id: UUID, contact_id: UUID, *, lock=False) -> Contact:
    query = select(Contact).where(Contact.workspace_id == workspace_id, Contact.id == contact_id)
    contact = await db.scalar(query.with_for_update() if lock else query)
    if contact is None:
        raise missing("Contato")
    return contact


async def subject_state(db, workspace_id, contact_id):
    state = await db.get(PrivacySubject, (workspace_id, contact_id))
    if state is None:
        state = PrivacySubject(workspace_id=workspace_id, contact_id=contact_id)
        db.add(state)
        await db.flush()
    return state


def request_info(request, subject, *, attachment_purge=None):
    return {
        "id": request.id, "contact_id": request.contact_id, "kind": request.kind, "status": request.status,
        "created_at": request.created_at, "verified_at": request.verified_at, "closed_at": request.closed_at,
        "retention_hold": subject.retention_hold, "consent": subject.consent, "anonymized_at": subject.anonymized_at,
        "attachment_purge": attachment_purge,
    }


async def list_requests(db, workspace_id, *, contact_id=None, status=None, offset=0, limit=50):
    query = (select(PrivacyRequest, PrivacySubject, Contact.name.label("contact_name"))
             .select_from(PrivacyRequest).join(PrivacySubject)
             .outerjoin(Contact, (Contact.id == PrivacyRequest.contact_id) & (Contact.workspace_id == workspace_id))
             .where(PrivacyRequest.workspace_id == workspace_id, PrivacySubject.workspace_id == workspace_id))
    if contact_id is not None:
        query = query.where(PrivacyRequest.contact_id == contact_id)
    if status is not None:
        query = query.where(PrivacyRequest.status == status)
    rows = (await db.execute(query.order_by(PrivacyRequest.created_at.desc(), PrivacyRequest.id)
                            .offset(offset).limit(limit))).all()
    purges = await privacy_attachments.summaries(db, workspace_id, [request.id for request, _, _ in rows])
    return [{**request_info(request, subject, attachment_purge=purges.get(request.id)), "contact_name": contact_name}
            for request, subject, contact_name in rows]


async def create_request(db, workspace_id, actor_id, contact_id, kind):
    await get_contact(db, workspace_id, contact_id, lock=True)
    subject = await subject_state(db, workspace_id, contact_id)
    if subject.anonymized_at is not None:
        raise conflict("Este cadastro já foi anonimizado.")
    existing = await db.scalar(select(PrivacyRequest.id).where(
        PrivacyRequest.workspace_id == workspace_id, PrivacyRequest.contact_id == contact_id,
        PrivacyRequest.kind == kind, PrivacyRequest.status.in_(("pending", "verified", "erasing")),
    ).limit(1))
    if existing:
        raise conflict("Já existe uma solicitação aberta deste tipo.")
    request = PrivacyRequest(workspace_id=workspace_id, contact_id=contact_id, kind=kind, created_by_id=actor_id)
    db.add(request)
    await db.flush()
    record_audit(db, workspace_id, actor_id, "privacy.request_created", "privacy_request", request.id, {"kind": kind})
    return request_info(request, subject)


async def remove_erp_links(db, workspace_id, contact_id):
    await db.execute(delete(ErpServiceLink).where(
        ErpServiceLink.workspace_id == workspace_id, ErpServiceLink.contact_id == contact_id,
    ))


async def revoke_subject_access(db, workspace_id, actor_id, contact_id):
    from app.services.billing_flow import revoke_for_contact as revoke_invoice_flow
    from app.services.contact_identity import revoke_for_contact as revoke_identity_links
    from app.services.document_requests import revoke_for_contact as revoke_document_requests
    from app.services.service_booking import revoke_for_contact as revoke_booking_requests
    from app.services.webchat_continuity import revoke_for_contact

    await revoke_for_contact(db, workspace_id, contact_id)
    await revoke_identity_links(db, workspace_id, contact_id)
    await revoke_document_requests(db, workspace_id, contact_id)
    await revoke_booking_requests(db, workspace_id, contact_id)
    await revoke_invoice_flow(db, workspace_id, contact_id)
    await remove_erp_links(db, workspace_id, contact_id)
    await db.execute(update(CampaignPermission).where(
        CampaignPermission.workspace_id == workspace_id, CampaignPermission.contact_id == contact_id,
        CampaignPermission.granted.is_(True),
    ).values(granted=False, source="privacy", actor_id=actor_id))


async def update_subject(db, workspace_id, actor_id, contact_id, changes):
    await get_contact(db, workspace_id, contact_id, lock=True)
    subject = await subject_state(db, workspace_id, contact_id)
    if subject.anonymized_at is not None:
        raise conflict("Este cadastro já foi anonimizado.")
    for key, value in changes.items():
        setattr(subject, key, value)
    if changes.get("consent") == "withdrawn":
        await revoke_subject_access(db, workspace_id, actor_id, contact_id)
    record_audit(db, workspace_id, actor_id, "privacy.subject_updated", "privacy_subject", contact_id, changes)
    return {"contact_id": contact_id, "consent": subject.consent, "retention_hold": subject.retention_hold}


async def get_subject(db, workspace_id, contact_id):
    await get_contact(db, workspace_id, contact_id)
    subject = await db.get(PrivacySubject, (workspace_id, contact_id))
    return {
        "contact_id": contact_id, "consent": subject.consent if subject else "unrecorded",
        "retention_hold": bool(subject and subject.retention_hold),
        "anonymized_at": subject.anonymized_at if subject else None,
    }


async def get_request(db, workspace_id, request_id, *, lock=False):
    query = select(PrivacyRequest).where(PrivacyRequest.workspace_id == workspace_id, PrivacyRequest.id == request_id)
    request = await db.scalar(query.with_for_update() if lock else query)
    if request is None:
        raise missing("Pedido")
    return request


async def review_request(db, workspace_id, actor_id, request_id, action):
    request = await get_request(db, workspace_id, request_id, lock=True)
    subject = await db.get(PrivacySubject, (workspace_id, request.contact_id))
    if action == "verify":
        if request.status != "pending":
            raise conflict("Apenas solicitações pendentes podem ser verificadas.")
        await get_contact(db, workspace_id, request.contact_id)
        request.status, request.verified_at, request.verified_by_id = "verified", now(), actor_id
    else:
        if request.status not in {"pending", "verified"}:
            raise conflict("Esta solicitação já foi encerrada.")
        request.status, request.closed_at = "rejected", now()
    record_audit(db, workspace_id, actor_id, f"privacy.request_{request.status}", "privacy_request", request.id)
    return request_info(request, subject)


def group_thread(conversation):
    return bool((conversation.channel_meta or {}).get("is_group") or (conversation.channel_meta or {}).get("group_jid"))


async def scope_threads(db, workspace_id, contact_id, *, lock=False):
    query = select(Conversation).where(
        Conversation.workspace_id == workspace_id, Conversation.contact_id == contact_id,
    ).order_by(Conversation.created_at, Conversation.id).limit(MAX_CONVERSATIONS + 1)
    rows = (await db.scalars(query.with_for_update() if lock else query)).all()
    if len(rows) > MAX_CONVERSATIONS:
        raise conflict("O atendimento excede o limite deste fluxo. Encaminhe para revisão manual.")
    return rows


async def subject_contacts(db, workspace_id, contact_id):
    entries = {}
    for model, name, fields in (
        (ContactPhone, "phones", ("phone", "label", "is_primary")),
        (ContactEmail, "emails", ("email", "label", "is_primary")),
        (ContactCustomAttribute, "custom_attributes", ("key", "value")),
    ):
        items = (await db.scalars(select(model).where(
            model.contact_id == contact_id, model.workspace_id == workspace_id,
        ).order_by(model.id).limit(MAX_MESSAGES + 1))).all()
        if len(items) > MAX_MESSAGES:
            raise conflict("O cadastro excede o limite deste fluxo. Encaminhe para revisão manual.")
        entries[name] = [{key: getattr(item, key) for key in fields} for item in items]
    return entries


async def prepare_request(db, workspace_id, request_id, kind, *, lock=False):
    request = await get_request(db, workspace_id, request_id, lock=True)
    if request.kind != kind or request.status != "verified":
        raise conflict("Confirme a identidade e o tipo da solicitação antes de continuar.")
    contact = await get_contact(db, workspace_id, request.contact_id, lock=lock)
    subject = await db.get(PrivacySubject, (workspace_id, contact.id))
    if subject.anonymized_at is not None:
        raise conflict("Este cadastro já foi anonimizado.")
    return request, contact, subject


async def export_subject(db, workspace_id, actor_id, request_id, *, include_files=False, group_phone=None):
    # Serialize with anonymization of the same contact and parallel exports of one request.
    request, contact, subject = await prepare_request(db, workspace_id, request_id, "export", lock=True)
    threads = await scope_threads(db, workspace_id, contact.id)
    individual = {thread.id: {"id": thread.id, "created_at": thread.created_at, "messages": []}
                  for thread in threads if not group_thread(thread)}
    messages = (await db.scalars(select(Message).where(
        Message.workspace_id == workspace_id, Message.conversation_id.in_(individual),
        Message.type.not_in((MessageType.internal_note, MessageType.activity)),
        Message.sender_type.in_((SenderType.contact, SenderType.agent, SenderType.bot)),
    ).order_by(Message.created_at, Message.id).limit(MAX_MESSAGES + 1))).all()
    if len(messages) > MAX_MESSAGES:
        raise conflict("O atendimento excede o limite deste fluxo. Encaminhe para revisão manual.")
    files = []
    for message in messages:
        if (message.metadata_ or {}).get("is_group") or (message.metadata_ or {}).get("group_jid") or (
            message.sender_type == SenderType.contact and message.sender_id != contact.id
        ):
            continue
        row = {
            "direction": "inbound" if message.sender_type == SenderType.contact else "outbound",
            "type": message.type, "content": message.content, "created_at": message.created_at,
            "has_attachments": bool(message.attachments),
        }
        privacy_export.describe_attachments(message, row, files)
        individual[message.conversation_id]["messages"].append(row)
    groups = []
    if group_phone is not None:
        grouped = await privacy_export.group_messages(
            db, workspace_id, actor_id, contact.id, group_phone,
            message_limit=MAX_MESSAGES - len(messages), group_limit=MAX_CONVERSATIONS - len(threads),
        )
        for conversation_id, participants in grouped.items():
            group = {"id": conversation_id, "messages": []}
            for message in participants:
                row = {"direction": "inbound", "type": message.type, "content": message.content,
                       "created_at": message.created_at, "has_attachments": bool(message.attachments)}
                privacy_export.describe_attachments(message, row, files)
                group["messages"].append(row)
            groups.append(group)
    erp_rows = await db.scalars(select(ErpServiceLink).where(
        ErpServiceLink.workspace_id == workspace_id, ErpServiceLink.contact_id == contact.id,
        ErpServiceLink.conversation_id.in_(individual),
    ))
    for row in erp_rows:
        individual[row.conversation_id]["erp_service"] = {
            "service_name": row.service_name, "external_ref": row.external_ref,
            "status": row.status, "observed_at": row.observed_at,
        }
    erp_events = (await db.scalars(select(ServiceOperationEvent).where(
        ServiceOperationEvent.source == ERP_SOURCE, ServiceOperationEvent.workspace_id == workspace_id,
        ServiceOperationEvent.contact_id == contact.id, ServiceOperationEvent.conversation_id.in_(individual),
        ServiceOperationEvent.action == "erp_service_observed",
    ).order_by(ServiceOperationEvent.occurred_at, ServiceOperationEvent.id).limit(MAX_MESSAGES + 1))).all()
    if len(erp_events) > MAX_MESSAGES:
        raise conflict("O histórico de serviço excede o limite desta exportação.")
    for event in erp_events:
        individual[event.conversation_id].setdefault("erp_history", []).append({
            "status": event.result.get("status"), "observed_at": event.result.get("observed_at"),
        })
    permissions = (await db.scalars(select(CampaignPermission).where(
        CampaignPermission.workspace_id == workspace_id, CampaignPermission.contact_id == contact.id,
    ).order_by(CampaignPermission.channel_account_id, CampaignPermission.number))).all()
    result = {
        "request_id": request.id, "exported_at": now(),
        "marketing_permissions": [{
            "number": row.number, "granted": row.granted, "source": row.source, "updated_at": row.updated_at,
        } for row in permissions],
        "contact": {
            **{field: getattr(contact, field) for field in ("id", "name", "document", "company", "type", "address", "created_at")},
            **await subject_contacts(db, workspace_id, contact.id),
            "consent": subject.consent,
        },
        "conversations": list(individual.values()),
        "group_conversations": groups,
        "excluded_group_conversations": len(threads) - len(individual),
        "limitations": [
            "O escopo abrange o cadastro e os atendimentos selecionados no CRM.",
            "As mensagens coletivas incluídas são as do número confirmado em grupos com vínculo comprovado.",
            "Arquivos indisponíveis ou sem referência segura aparecem no inventário para revisão.",
            "Notas internas, backups, eventos brutos e cópias de provedores exigem tratamento separado.",
        ],
    }
    archive = await privacy_export.build_zip(result, files) if include_files else None
    request.status, request.closed_at = "completed", now()
    record_audit(db, workspace_id, actor_id, "privacy.export_downloaded", "privacy_request", request.id, {
        "format": "zip" if include_files else "json", "groups": len(groups),
    })
    return result, archive


async def reject_unmanaged_references(db, workspace_id, ids_by_table, *, group_task_ids=()):
    # Read constraints from the installed schema so a new dependent table fails closed.
    connection = await db.connection()
    def references(sync):
        inspector = inspect(sync)
        return inspector.get_multi_foreign_keys(), inspector.get_multi_columns()

    foreign_keys, columns = await connection.run_sync(references)
    for (schema, name), links in foreign_keys.items():
        for link in links:
            parent = link["referred_table"]
            if not ids_by_table.get(parent):
                continue
            if "id" not in link["referred_columns"]:
                continue
            position = link["referred_columns"].index("id")
            target_column = column(link["constrained_columns"][position], Uuid())
            scope = target_column.in_(ids_by_table[parent])
            if name in RETAINED_REFERENCES[parent]:
                if not any(field["name"] == "workspace_id" for field in columns[(schema, name)]):
                    continue
                workspace_column = column("workspace_id", Uuid())
                dependent = table(name, target_column, workspace_column, schema=schema)
                scope = scope & workspace_column.is_distinct_from(workspace_id)
            elif parent == "messages" and name == "group_tasks" and group_task_ids:
                workspace_column = column("workspace_id", Uuid())
                task_id = column("id", Uuid())
                dependent = table(name, target_column, workspace_column, task_id, schema=schema)
                scope = scope & or_(workspace_column.is_distinct_from(workspace_id), task_id.not_in(group_task_ids))
            else:
                dependent = table(name, target_column, schema=schema)
            reference = await db.scalar(select(target_column).select_from(dependent).where(scope).limit(1))
            if reference is not None:
                raise conflict("Há registros vinculados que exigem revisão manual.")


async def preview_group_erase(db, workspace_id, actor_id, request_id, phone):
    request, _, subject = await prepare_request(db, workspace_id, request_id, "group_erase", lock=True)
    if subject.retention_hold:
        raise conflict("A retenção ativa impede a anonimização.")
    selection = await privacy_groups.get_selection(
        db, request, actor_id, phone, message_limit=MAX_MESSAGES, group_limit=MAX_CONVERSATIONS,
    )
    return selection.summary(request_id)


async def anonymize_group(db, workspace_id, actor_id, request_id, phone, scope):
    current = await get_request(db, workspace_id, request_id, lock=True)
    if current.kind == "group_erase" and current.status == "erasing":
        subject = await db.get(PrivacySubject, (workspace_id, current.contact_id))
        purges = await privacy_attachments.summaries(db, workspace_id, [current.id])
        return {**request_info(current, subject, attachment_purge=purges.get(current.id)), "limitations": LIMITATIONS}
    request, _, subject = await prepare_request(db, workspace_id, request_id, "group_erase", lock=True)
    if subject.retention_hold:
        raise conflict("A retenção ativa impede a anonimização.")
    selection = await privacy_groups.get_selection(
        db, request, actor_id, phone, message_limit=MAX_MESSAGES, group_limit=MAX_CONVERSATIONS, lock=True,
    )
    summary = selection.summary(request.id)
    if summary["scope"] != scope or not selection.messages:
        raise conflict("As mensagens ou tarefas mudaram. Confira novamente o escopo da anonimização.")
    await reject_unmanaged_references(db, workspace_id, {
        "messages": [message.id for message in selection.messages],
    }, group_task_ids=[task.id for task in selection.tasks])
    started = now()
    attachment_count = await privacy_attachments.schedule(db, request, selection.messages, started)
    await privacy_groups.redact_group(db, workspace_id, selection, limit=MAX_MESSAGES * 4)
    request.status = "erasing" if attachment_count else "completed"
    request.closed_at = None if attachment_count else started
    record_audit(db, workspace_id, actor_id, "privacy.group_messages_anonymized", "privacy_request", request.id, {
        key: summary[key] for key in ("groups", "messages", "tasks", "attachments")
    })
    purge = {"total": attachment_count, "removed": 0, "issues": []} if attachment_count else None
    return {**request_info(request, subject, attachment_purge=purge), "limitations": LIMITATIONS}


async def individual_redaction_content(db, workspace_id, contact, *, require_closed=True):
    threads = await scope_threads(db, workspace_id, contact.id, lock=True)
    if any(group_thread(thread) or (require_closed and thread.status != ConversationStatus.resolved) for thread in threads):
        raise conflict("Grupos e atendimentos ainda abertos exigem revisão manual.")
    conversation_ids = [thread.id for thread in threads]
    rows = (await db.scalars(select(Message).where(
        Message.workspace_id == workspace_id, Message.conversation_id.in_(conversation_ids),
    ).order_by(Message.id).limit(MAX_MESSAGES + 1).with_for_update())).all()
    if len(rows) > MAX_MESSAGES:
        raise conflict("O atendimento excede o limite deste fluxo. Encaminhe para revisão manual.")
    if any((message.metadata_ or {}).get("is_group") or (message.metadata_ or {}).get("group_jid") or
           (message.sender_type == SenderType.contact and message.sender_id != contact.id) or
           ((message.metadata_ or {}).get("shared_whatsapp") or {}).get("state") in {"queued", "unknown"}
           for message in rows):
        raise conflict("Mensagens coletivas ou envios pendentes exigem revisão manual.")
    return threads, rows


async def remove_individual_references(db, workspace_id, contact_id, threads, rows):
    conversation_ids = [thread.id for thread in threads]
    await db.execute(delete(CampaignTarget).where(
        CampaignTarget.campaign_id.in_(select(Campaign.id).where(Campaign.workspace_id == workspace_id)),
        CampaignTarget.conversation_id.in_(conversation_ids),
    ))
    await db.execute(delete(CampaignPermission).where(
        CampaignPermission.workspace_id == workspace_id, CampaignPermission.contact_id == contact_id,
    ))
    from app.services.billing_flow import revoke_for_contact as revoke_invoice_flow
    from app.services.contact_identity import scope as identity_scope

    await revoke_invoice_flow(db, workspace_id, contact_id)
    await remove_erp_links(db, workspace_id, contact_id)
    await db.execute(delete(ServiceOperationEvent).where(
        ServiceOperationEvent.source == ERP_SOURCE, ServiceOperationEvent.workspace_id == workspace_id,
        ServiceOperationEvent.contact_id == contact_id,
    ))
    await db.execute(delete(ContactIdentityLink).where(identity_scope(workspace_id, contact_id)))
    await reject_unmanaged_references(db, workspace_id, {
        "contacts": [contact_id], "conversations": conversation_ids, "messages": [message.id for message in rows],
    })

async def redact_individual_content(db, workspace_id, contact, threads, rows):
    conversation_ids = [thread.id for thread in threads]
    for model in CONTACT_DETAILS:
        await db.execute(delete(model).where(model.workspace_id == workspace_id, model.contact_id == contact.id))
    for message in rows:
        message.content = None
        message.attachments = []
        message.metadata_ = {}
    for thread in threads:
        thread.channel_meta = {}
        thread.resolve_note = None
    await db.execute(update(ConversationEvent).where(
        ConversationEvent.workspace_id == workspace_id, ConversationEvent.conversation_id.in_(conversation_ids),
    ).values(payload={}))
    await db.execute(update(MentionInbox).where(
        MentionInbox.workspace_id == workspace_id, MentionInbox.conversation_id.in_(conversation_ids),
    ).values(snippet=""))
    contact.name = "Contato anonimizado"
    contact.document = contact.avatar_url = contact.company = contact.integration_id = None
    contact.address = {}
    contact.is_priority = False


async def anonymize_subject(db, workspace_id, actor_id, request_id):
    current = await get_request(db, workspace_id, request_id, lock=True)
    if current.kind == "anonymize" and current.status == "erasing":
        subject = await db.get(PrivacySubject, (workspace_id, current.contact_id))
        purges = await privacy_attachments.summaries(db, workspace_id, [current.id])
        return {**request_info(current, subject, attachment_purge=purges.get(current.id)), "limitations": LIMITATIONS}
    request, contact, subject = await prepare_request(db, workspace_id, request_id, "anonymize", lock=True)
    if subject.retention_hold:
        raise conflict("A retenção ativa impede a anonimização.")
    threads, rows = await individual_redaction_content(db, workspace_id, contact)
    await remove_individual_references(db, workspace_id, contact.id, threads, rows)
    started = now()
    attachment_count = await privacy_attachments.schedule(db, request, rows, started)
    await redact_individual_content(db, workspace_id, contact, threads, rows)
    subject.anonymized_at = started
    request.status = "erasing" if attachment_count else "completed"
    request.closed_at = None if attachment_count else started
    record_audit(db, workspace_id, actor_id, "privacy.subject_anonymized", "privacy_request", request.id)
    purge = {"total": attachment_count, "removed": 0, "issues": []} if attachment_count else None
    return {**request_info(request, subject, attachment_purge=purge), "limitations": LIMITATIONS}


async def list_audit(db, workspace_id, *, action=None, request_id=None, contact_id=None, offset=0, limit=50):
    query = select(SecurityAuditLog).where(
        SecurityAuditLog.workspace_id == workspace_id, SecurityAuditLog.action.in_(AUDIT_ACTIONS),
    )
    if action is not None:
        query = query.where(SecurityAuditLog.action == action)
    if request_id is not None:
        query = query.where(SecurityAuditLog.target_type == "privacy_request", SecurityAuditLog.target_id == request_id)
    if contact_id is not None:
        request_ids = select(PrivacyRequest.id).where(
            PrivacyRequest.workspace_id == workspace_id, PrivacyRequest.contact_id == contact_id,
        )
        query = query.where(or_(
            (SecurityAuditLog.target_type == "privacy_subject") & (SecurityAuditLog.target_id == contact_id),
            (SecurityAuditLog.target_type == "privacy_request") & SecurityAuditLog.target_id.in_(request_ids),
        ))
    rows = (await db.scalars(query.order_by(SecurityAuditLog.created_at.desc(), SecurityAuditLog.id)
                            .offset(offset).limit(limit))).all()
    visible_changes = {
        "privacy.subject_updated": ("consent", "retention_hold"),
        "privacy.group_messages_anonymized": ("groups", "messages", "tasks", "attachments"),
    }
    return [{
        **{field: getattr(item, field) for field in ("id", "user_id", "action", "target_id", "target_type", "created_at")},
        "changes": {key: item.new_value[key] for key in visible_changes.get(item.action, ())
                    if item.new_value and key in item.new_value},
    } for item in rows]

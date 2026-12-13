from __future__ import annotations

import base64
from collections.abc import Iterable, Iterator
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import os
import re
from typing import Annotated, Literal
from uuid import UUID, uuid4

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from pydantic import AwareDatetime, BaseModel, ConfigDict, StringConstraints, ValidationError
from sqlalchemy import func, or_, select, text, union, update
from sqlalchemy.dialects.postgresql import insert

from app.core.config import settings
from app.models.audit import SecurityAuditLog
from app.models.commercial import GroupTask
from app.models.contact import Contact
from app.models.conversation import CannedResponse, Conversation, Message
from app.models.enums import MessageOrigin, MessageType, SenderType
from app.models.privacy import PrivacyAttachmentPurge, PrivacyRestoreFileBlock, PrivacySubject
from app.models.workspace import Workspace
from app.services import privacy, privacy_attachments, privacy_export, privacy_groups


EVIDENCE_LABEL = b"crm-privacy-recovery:v1"
MAX_PACK_BYTES = 32 * 1024 * 1024
MAX_ROWS = 100_000
BATCH_SIZE = 500
RESTORE_NAME = re.compile(r"crm_restore_[a-z0-9_]{1,50}")
RECEIPT_ACTION = "privacy.recovery_applied"
STORAGE_RECEIPT_ACTION = "privacy.recovery_storage_verified"
Fingerprint = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]


class RecoveryError(ValueError):
    """A check that prevents the staged recovery from being used."""


class SubjectMarker(BaseModel):
    model_config = ConfigDict(extra="forbid")
    contact_id: UUID
    anonymized_at: AwareDatetime | None
    withdrawn: bool


class GroupMarker(BaseModel):
    model_config = ConfigDict(extra="forbid")
    message_id: UUID
    conversation_id: UUID
    sender_id: UUID


class RecoveryPack(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: Literal[1] = 1
    capture_id: UUID
    workspace_id: UUID
    captured_at: AwareDatetime
    batch_id: UUID | None = None
    subjects: list[SubjectMarker]
    group_messages: list[GroupMarker]
    fingerprints: list[Fingerprint]


def utc_now():
    return datetime.now(timezone.utc)


def decode_key(encoded: str) -> bytes:
    try:
        key = base64.b64decode(encoded, validate=True)
    except (TypeError, ValueError):
        raise RecoveryError("Informe a chave de recuperação em base64.") from None
    if len(key) != 32 or key == bytes(32):
        raise RecoveryError("Use uma chave de recuperação independente de 32 bytes.")
    return key


def seal_pack(pack: RecoveryPack, key: bytes) -> bytes:
    excluded = {"batch_id"} if pack.batch_id is None else set()
    plaintext = pack.model_dump_json(exclude=excluded).encode()
    nonce = os.urandom(12)
    payload = EVIDENCE_LABEL + nonce + AESGCM(key).encrypt(nonce, plaintext, EVIDENCE_LABEL)
    if len(payload) > MAX_PACK_BYTES:
        raise RecoveryError("O manifesto excede o tamanho que pode ser reaplicado de uma vez.")
    return payload


def open_pack(data: bytes, key: bytes, workspace_id: UUID, required_through: datetime) -> RecoveryPack:
    prefix = len(EVIDENCE_LABEL)
    if not data.startswith(EVIDENCE_LABEL) or len(data) > MAX_PACK_BYTES:
        raise RecoveryError("Formato de manifesto desconhecido ou grande demais.")
    try:
        plain = AESGCM(key).decrypt(data[prefix:prefix + 12], data[prefix + 12:], EVIDENCE_LABEL)
        pack = RecoveryPack.model_validate_json(plain)
    except (InvalidTag, ValidationError, ValueError):
        raise RecoveryError("O manifesto está incompleto, alterado ou usa outra chave.") from None
    if pack.workspace_id != workspace_id:
        raise RecoveryError("O manifesto pertence a outro workspace.")
    if required_through.utcoffset() is None or pack.captured_at < required_through:
        raise RecoveryError("A captura é anterior ao ponto de privacidade exigido.")
    if pack.captured_at > utc_now() + timedelta(minutes=1):
        raise RecoveryError("O horário da captura está no futuro.")
    for records in (pack.subjects, pack.group_messages, pack.fingerprints):
        if len(records) > MAX_ROWS:
            raise RecoveryError("O manifesto excede o limite de registros de recuperação.")
    return pack


async def bounded_rows(db, statement):
    rows = (await db.execute(statement.limit(MAX_ROWS + 1))).all()
    if len(rows) > MAX_ROWS:
        raise RecoveryError("O escopo excede o limite de uma recuperação. Divida ou revise a operação.")
    return rows


async def begin_capture(db):
    """Begin on a fresh transaction and hold one read-only snapshot."""
    await db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    return await db.scalar(select(func.transaction_timestamp()))


async def workspace_ids(db):
    return [row.id for row in await bounded_rows(db, select(Workspace.id).order_by(Workspace.id))]


async def capture(db, workspace_id):
    captured = await begin_capture(db)
    if not await db.get(Workspace, workspace_id):
        raise RecoveryError("Workspace não encontrado na origem.")
    return await capture_workspace(db, workspace_id, captured)


async def capture_workspace(db, workspace_id, captured, *, batch_id=None):
    subjects = await bounded_rows(db, select(
        PrivacySubject.contact_id, PrivacySubject.anonymized_at, PrivacySubject.consent,
    ).where(PrivacySubject.workspace_id == workspace_id, or_(
        PrivacySubject.anonymized_at.is_not(None), PrivacySubject.consent == "withdrawn",
    )))
    history = await bounded_rows(db, select(SecurityAuditLog.target_id).where(
        SecurityAuditLog.workspace_id == workspace_id, SecurityAuditLog.target_type == "privacy_subject",
        SecurityAuditLog.action == "privacy.subject_updated",
        SecurityAuditLog.new_value["consent"].as_string() == "withdrawn",
        SecurityAuditLog.target_id.is_not(None),
    ).distinct())
    subject_map = {row.contact_id: SubjectMarker(
        contact_id=row.contact_id, anonymized_at=row.anonymized_at, withdrawn=row.consent == "withdrawn",
    ) for row in subjects}
    for (contact_id,) in history:
        marker = subject_map.get(contact_id)
        subject_map[contact_id] = SubjectMarker(
            contact_id=contact_id, anonymized_at=marker.anonymized_at if marker else None, withdrawn=True,
        )
    if len(subject_map) > MAX_ROWS:
        raise RecoveryError("Há titulares demais para um manifesto de recuperação.")

    meta = Message.metadata_
    group_rows = await bounded_rows(db, select(Message.id, Message.conversation_id, Message.sender_id).where(
        Message.workspace_id == workspace_id, func.jsonb_typeof(meta["is_group"]) == "boolean",
        meta["is_group"].as_string() == "true", func.jsonb_typeof(meta["privacy_anonymized"]) == "boolean",
        meta["privacy_anonymized"].as_string() == "true",
        Message.sender_type == SenderType.contact,
        Message.origin == MessageOrigin.customer,
        Message.content.is_(None), Message.attachments == [],
    ))
    return RecoveryPack(
        capture_id=uuid4(), workspace_id=workspace_id, captured_at=captured, batch_id=batch_id,
        subjects=[subject_map[key] for key in sorted(subject_map)],
        group_messages=[GroupMarker(message_id=row.id, conversation_id=row.conversation_id, sender_id=row.sender_id)
                        for row in sorted(group_rows, key=lambda row: row.id)],
        fingerprints=sorted(await blocked_fingerprints(db, workspace_id)),
    )


async def blocked_fingerprints(db, workspace_id):
    query = union(
        select(PrivacyAttachmentPurge.fingerprint).where(PrivacyAttachmentPurge.workspace_id == workspace_id),
        select(PrivacyRestoreFileBlock.fingerprint).where(PrivacyRestoreFileBlock.workspace_id == workspace_id),
    )
    return {row[0] for row in await bounded_rows(db, query)}


async def require_staging(db, workspace_id=None):
    database = await db.scalar(select(func.current_database()))
    if not isinstance(database, str) or RESTORE_NAME.fullmatch(database) is None:
        raise RecoveryError("A base de destino precisa ser isolada e ter nome crm_restore_<identificador>.")
    if workspace_id is not None and not await db.get(Workspace, workspace_id):
        raise RecoveryError("Workspace não encontrado no backup restaurado.")
    locked = await db.scalar(text("SELECT pg_try_advisory_xact_lock(hashtextextended(:target, 0))"),
                             {"target": f"privacy-restore:{database}"})
    if not locked:
        raise RecoveryError("Outra recuperação está em andamento na base isolada.")
    session_present = await db.scalar(text("""
        SELECT EXISTS (
            SELECT 1 FROM pg_stat_activity
            WHERE datname = current_database() AND pid <> pg_backend_pid()
              AND backend_type = 'client backend'
        )
    """))
    if session_present:
        raise RecoveryError("Desconecte os outros clientes da base restaurada antes de continuar.")


def batches(values):
    for offset in range(0, len(values), BATCH_SIZE):
        yield values[offset:offset + BATCH_SIZE]


def collect_attachment_keys(messages, keys):
    for message in messages:
        for attachment in message.attachments:
            key = privacy_export.storage_key(message, attachment)
            if key is None:
                raise RecoveryError("Há anexos externos ou sem vínculo comprovado na cópia restaurada.")
            keys.add(key)
    if len(keys) > MAX_ROWS:
        raise RecoveryError("O escopo de anexos excede o limite de recuperação.")


async def restore_subject(db, workspace_id, marker: SubjectMarker, keys) -> bool:
    contact = await db.get(Contact, marker.contact_id, with_for_update=True)
    if contact is None:
        return False
    if contact.workspace_id != workspace_id:
        raise RecoveryError("O titular restaurado pertence a outro workspace.")
    subject = await privacy.subject_state(db, workspace_id, contact.id)
    if marker.anonymized_at and subject.retention_hold:
        raise RecoveryError("Uma retenção da base restaurada exige revisão antes de reaplicar a anonimização.")
    if marker.withdrawn or marker.anonymized_at:
        subject.consent = "withdrawn"
        await privacy.revoke_subject_access(db, workspace_id, None, contact.id)
    if marker.anonymized_at:
        threads, messages = await privacy.individual_redaction_content(db, workspace_id, contact, require_closed=False)
        collect_attachment_keys(messages, keys)
        await privacy.remove_individual_references(db, workspace_id, contact.id, threads, messages)
        await privacy.redact_individual_content(db, workspace_id, contact, threads, messages)
        subject.anonymized_at = max(marker.anonymized_at, subject.anonymized_at or marker.anonymized_at)
    return True


async def restore_group_batch(db, workspace_id, markers, keys):
    by_id = {marker.message_id: marker for marker in markers}
    statement = select(Message, Conversation).join(Conversation, Conversation.id == Message.conversation_id)
    rows = (await db.execute(statement.where(Message.id.in_(by_id)).order_by(Message.id).with_for_update())).all()
    messages = {}
    for message, conversation in rows:
        marker = by_id[message.id]
        if (message.workspace_id != workspace_id or conversation.workspace_id != workspace_id
                or message.sender_type != SenderType.contact or message.origin != MessageOrigin.customer
                or message.type in (MessageType.internal_note, MessageType.activity)
                or message.sender_id != marker.sender_id or conversation.contact_id != marker.sender_id
                or conversation.id != marker.conversation_id or not privacy.group_thread(conversation)):
            raise RecoveryError("Uma mensagem coletiva não corresponde ao protocolo original.")
        messages[message.id] = message
    if not messages:
        return 0
    tasks = (await db.scalars(select(GroupTask).where(
        GroupTask.source_message_id.in_(messages),
    ).order_by(GroupTask.id).limit(MAX_ROWS + 1).with_for_update())).all()
    if len(tasks) > MAX_ROWS or any(
        task.workspace_id != workspace_id or task.conversation_id != messages[task.source_message_id].conversation_id
        for task in tasks
    ):
        raise RecoveryError("Há tarefas de grupo que exigem revisão antes de restaurar.")
    await privacy.reject_unmanaged_references(db, workspace_id, {"messages": list(messages)},
                                              group_task_ids=[task.id for task in tasks])
    rows = list(messages.values())
    collect_attachment_keys(rows, keys)
    await privacy_groups.redact_group(db, workspace_id, privacy_groups.GroupSelection(rows, tasks),
                                       limit=privacy.MAX_MESSAGES * 4)
    return len(rows)


async def check_remaining_attachment_references(db, workspace_id, blocked):
    if not blocked:
        return
    prefix = f"{workspace_id}/"
    for model in (Message, CannedResponse):
        query = select(model.attachments).where(model.attachments != []).execution_options(yield_per=BATCH_SIZE)
        rows = await db.stream_scalars(query)
        try:
            async for attachments in rows:
                if any(isinstance(key, str) and key.startswith(prefix)
                       and privacy_attachments.key_fingerprint(key) in blocked
                       for key in privacy_attachments.attachment_keys(attachments)):
                    raise RecoveryError("Um arquivo retirado ainda está vinculado a outro atendimento ou resposta rápida.")
        finally:
            await rows.close()


async def find_receipt(db, pack):
    return await db.scalar(select(SecurityAuditLog).where(
        SecurityAuditLog.workspace_id == pack.workspace_id, SecurityAuditLog.action == RECEIPT_ACTION,
        SecurityAuditLog.target_type == "privacy_recovery", SecurityAuditLog.target_id == pack.capture_id,
    ))


async def record_storage_verification(db, pack, payload):
    previous = await db.scalar(select(SecurityAuditLog.id).where(
        SecurityAuditLog.workspace_id == pack.workspace_id, SecurityAuditLog.action == STORAGE_RECEIPT_ACTION,
        SecurityAuditLog.target_type == "privacy_recovery", SecurityAuditLog.target_id == pack.capture_id,
        SecurityAuditLog.new_value == payload,
    ).limit(1))
    if previous is None:
        db.add(SecurityAuditLog(workspace_id=pack.workspace_id, action=STORAGE_RECEIPT_ACTION,
                                target_type="privacy_recovery", target_id=pack.capture_id, new_value=payload))


def block_digest(blocks):
    return sha256("\n".join(sorted(blocks)).encode()).hexdigest()


def require_block_receipt(receipt, blocks):
    recorded = receipt.new_value or {}
    if recorded.get("block_sha256") != block_digest(blocks):
        raise RecoveryError("Os bloqueios divergem do comprovante. Restaure outra cópia e reaplique o manifesto.")


async def replay(db, pack: RecoveryPack):
    """Apply only within one caller-managed transaction, with no external operations."""
    await require_staging(db, pack.workspace_id)
    receipt = await find_receipt(db, pack)
    if receipt is not None:
        require_block_receipt(receipt, await blocked_fingerprints(db, pack.workspace_id))
    keys = set()
    subjects = groups = 0
    for subject in pack.subjects:
        subjects += int(await restore_subject(db, pack.workspace_id, subject, keys))
    for chunk in batches(pack.group_messages):
        groups += await restore_group_batch(db, pack.workspace_id, chunk, keys)
    await db.flush()
    blocked = set(pack.fingerprints) | {privacy_attachments.key_fingerprint(key) for key in keys}
    effective_blocks = blocked | await blocked_fingerprints(db, pack.workspace_id)
    if len(effective_blocks) > MAX_ROWS:
        raise RecoveryError("Os marcadores de arquivo excedem o limite de recuperação.")
    await check_remaining_attachment_references(db, pack.workspace_id, effective_blocks)
    for batch in batches(sorted(blocked)):
        await db.execute(insert(PrivacyRestoreFileBlock).values([
            {"workspace_id": pack.workspace_id, "fingerprint": digest} for digest in batch
        ]).on_conflict_do_nothing())
    counts = {"subjects": subjects, "group_messages": groups, "attachment_blocks": len(effective_blocks)}
    if receipt is None:
        db.add(SecurityAuditLog(workspace_id=pack.workspace_id, action=RECEIPT_ACTION,
                                target_type="privacy_recovery", target_id=pack.capture_id,
                                new_value={**counts, "block_sha256": block_digest(effective_blocks)}))
    else:
        require_block_receipt(receipt, effective_blocks)
    return counts


def allowed_entries(entries: Iterable[str], workspace_id: UUID, blocked: set[str]) -> Iterator[str]:
    """A versioned inventory may repeat keys. Filter every instance of an exact key."""
    prefix = f"{workspace_id}/"
    for key in entries:
        segments = key.split("/")
        if (not key.startswith(prefix) or any(part in ("", ".", "..") for part in segments)
                or "\\" in key or len(key.encode()) > 1024 or not key.isprintable()):
            raise RecoveryError("O inventário deve conter somente chaves exatas deste workspace.")
        if privacy_attachments.key_fingerprint(key) not in blocked:
            yield key


async def verified_storage_blocks(db, pack):
    await require_staging(db, pack.workspace_id)
    receipt = await find_receipt(db, pack)
    if receipt is None:
        raise RecoveryError("Reaplique o manifesto na base isolada antes de verificar os arquivos.")
    blocks = await blocked_fingerprints(db, pack.workspace_id)
    require_block_receipt(receipt, blocks)
    return blocks


async def reconcile_storage_references(db, workspace_id, selected_keys, target_bucket, *, relink=False):
    prefix = f"{workspace_id}/"
    missing = set()
    relinked = 0
    for model in (Message, CannedResponse):
        query = select(model.id, model.attachments).where(
            model.workspace_id == workspace_id, model.attachments != [],
        ).execution_options(yield_per=BATCH_SIZE)
        rows = await db.stream(query)
        try:
            async for row_id, attachments in rows:
                restored = list(attachments)
                for index, item in enumerate(attachments):
                    if not isinstance(item, dict) or item.get("ready") is False or item.get("key") is None:
                        continue
                    key = item["key"]
                    if (not isinstance(key, str) or not key.startswith(prefix)
                            or item.get("bucket") not in (None, settings.minio_bucket, target_bucket)):
                        raise RecoveryError("Há um vínculo de arquivo com outro workspace ou bucket que exige revisão.")
                    if key not in selected_keys:
                        missing.add(privacy_attachments.key_fingerprint(key))
                    elif relink and (item.get("bucket") != target_bucket or "url" in item):
                        replacement = {**item, "bucket": target_bucket}
                        replacement.pop("url", None)
                        restored[index] = replacement
                        relinked += 1
                if len(missing) > MAX_ROWS:
                    raise RecoveryError("Há arquivos demais faltando no inventário do backup.")
                if restored != attachments:
                    await db.execute(update(model).where(model.id == row_id, model.workspace_id == workspace_id)
                                     .values(attachments=restored, updated_at=model.updated_at))
        finally:
            await rows.close()
    if missing:
        raise RecoveryError(f"O inventário não inclui {len(missing)} objeto(s) referenciado(s) no banco restaurado.")
    return relinked

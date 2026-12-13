"""Confirm the exact group messages and dependent tasks before redacting them."""

from dataclasses import dataclass
from hashlib import sha256
import json
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import or_, select, update

from app.models.catalog import MentionInbox
from app.models.commercial import GroupTask
from app.models.conversation import ConversationEvent, Message
from app.services.privacy_export import group_messages


TASK_STATUSES = {"open", "in_progress", "done", "cancelled"}


@dataclass(frozen=True)
class GroupSelection:
    messages: list[Message]
    tasks: list[GroupTask]

    def summary(self, request_id: UUID):
        # A stable digest ties the irreversible action to the scope the administrator saw.
        stamp = [[str(item.id), str(item.updated_at)] for item in (*self.messages, *self.tasks)]
        scope = sha256(json.dumps([str(request_id), sorted(stamp)], separators=(",", ":")).encode()).hexdigest()
        return {
            "scope": scope, "groups": len({message.conversation_id for message in self.messages}),
            "messages": len(self.messages), "tasks": len(self.tasks),
            "attachments": sum(len(message.attachments) for message in self.messages),
        }


async def get_selection(db, request, actor_id, phone, *, message_limit, group_limit, lock=False):
    grouped = await group_messages(
        db, request.workspace_id, actor_id, request.contact_id, phone,
        message_limit=message_limit, group_limit=group_limit, lock=lock,
    )
    by_id = {message.id: message for messages in grouped.values() for message in messages}
    if not by_id:
        return GroupSelection([], [])
    query = select(GroupTask).where(GroupTask.source_message_id.in_(by_id)).order_by(GroupTask.id)
    if lock:
        query = query.with_for_update()
    tasks = (await db.scalars(query.limit(message_limit + 1))).all()
    if len(tasks) > message_limit:
        raise HTTPException(413, "A quantidade de tarefas vinculadas excede o limite desta solicitação.")
    if any(task.workspace_id != request.workspace_id or task.conversation_id != by_id[task.source_message_id].conversation_id
           for task in tasks):
        raise HTTPException(409, "Uma tarefa vinculada à mensagem precisa de revisão.")
    return GroupSelection(list(by_id.values()), tasks)


def _safe_event_payload(payload):
    result = {}
    for field in ("message_id", "source_message_id", "task_id", "previous_demand_id", "demand_id"):
        value = payload.get(field)
        if isinstance(value, str):
            try:
                result[field] = str(UUID(value))
            except ValueError:
                pass
    for field in ("status", "previous_status"):
        value = payload.get(field)
        if isinstance(value, str) and value in TASK_STATUSES:
            result[field] = value
    return result


async def redact_group(db, workspace_id, selection, *, limit):
    by_message = {str(message.id): message.conversation_id for message in selection.messages}
    by_task = {str(task.id): task.conversation_id for task in selection.tasks}
    payload = ConversationEvent.payload
    fields = (payload["message_id"].as_string(), payload["source_message_id"].as_string())
    events = (await db.scalars(select(ConversationEvent).where(
        ConversationEvent.workspace_id == workspace_id,
        ConversationEvent.conversation_id.in_(set(by_message.values())),
        or_(fields[0].in_(by_message), fields[1].in_(by_message), payload["task_id"].as_string().in_(by_task)),
    ).order_by(ConversationEvent.id).limit(limit + 1).with_for_update())).all()
    if len(events) > limit:
        raise HTTPException(413, "A trilha vinculada excede o limite desta solicitação.")
    for event in events:
        data = event.payload or {}
        if (by_message.get(str(data.get("message_id"))) == event.conversation_id
                or by_message.get(str(data.get("source_message_id"))) == event.conversation_id
                or by_task.get(str(data.get("task_id"))) == event.conversation_id):
            event.payload = _safe_event_payload(data)

    await db.execute(update(MentionInbox).where(
        MentionInbox.workspace_id == workspace_id,
        MentionInbox.message_id.in_([message.id for message in selection.messages]),
    ).values(snippet=None))
    for message in selection.messages:
        message.content = None
        message.attachments = []
        message.metadata_ = {"is_group": True, "privacy_anonymized": True}
    for task in selection.tasks:
        task.participant_id = None
        task.participant_name = None
        task.request_fingerprint = "0" * 64
        task.title = "Tarefa de mensagem anonimizada"

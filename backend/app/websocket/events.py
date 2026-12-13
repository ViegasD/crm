"""Reference-only notifications queued in the transaction that changed a record."""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter
from sqlalchemy import func, select


CHANNEL = "crm_realtime_v1"


class MessageChange(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["message.new", "message.updated"]
    workspace_id: UUID
    conversation_id: UUID
    message_id: UUID


class OperationalChange(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["operational.updated"] = "operational.updated"
    workspace_id: UUID
    notification_id: UUID


EVENT = TypeAdapter(Annotated[MessageChange | OperationalChange, Field(discriminator="type")])


def notify(event: MessageChange | OperationalChange):
    return select(func.pg_notify(CHANNEL, event.model_dump_json()))

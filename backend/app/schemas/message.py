import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app.core.config import settings
from app.core.minio import generate_presigned_url
from app.models.enums import MessageOrigin, MessageType, SenderType


class AttachmentOut(BaseModel):
    key: str
    bucket: str
    url: str
    name: str
    mime_type: str
    size_bytes: int


class MessageOut(BaseModel):
    model_config = {"from_attributes": True}

    id: uuid.UUID
    conversation_id: uuid.UUID
    sender_type: SenderType
    sender_id: uuid.UUID
    sender_name: str | None = None
    group_participant_id: str | None = None
    anonymized: bool = False
    origin: MessageOrigin
    content: str | None
    type: MessageType
    attachments: list[dict]
    is_read: bool
    shared_whatsapp_origin: str | None = None
    provider_status: str | None = None
    provider_status_updated_at: datetime | None = None
    provider_status_error: str | None = None
    created_at: datetime


TEMPLATE_PARAMETER_NAME = r"^[a-z_]{1,64}$"
TemplateText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)]


class NamedTemplateVariable(BaseModel):
    model_config = ConfigDict(extra="forbid")

    component: Literal["header", "body"]
    name: str = Field(pattern=TEMPLATE_PARAMETER_NAME)


class NamedTemplateParameter(NamedTemplateVariable):
    value: TemplateText


class WhatsAppTemplateRequest(BaseModel):
    id: str = Field(min_length=1, max_length=64, pattern=r"^[0-9]+$")
    name: str = Field(min_length=1, max_length=512, pattern=r"^[a-z0-9_]+$")
    language: str = Field(min_length=2, max_length=12, pattern=r"^[A-Za-z_]+$")
    parameters: list[TemplateText] = Field(default_factory=list, max_length=20)
    named_parameters: list[NamedTemplateParameter] = Field(default_factory=list, max_length=20)
    media_key: str | None = Field(default=None, min_length=1, max_length=512)
    url_suffixes: list[Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-][A-Za-z0-9_.~-]{0,199}$")]] = Field(
        default_factory=list, max_length=10,
    )

    @model_validator(mode="after")
    def validate_parameter_format(self):
        if self.parameters and self.named_parameters:
            raise ValueError("Use parâmetros nomeados ou posicionais.")
        keys = {(item.component, item.name) for item in self.named_parameters}
        if len(keys) != len(self.named_parameters):
            raise ValueError("Uma variável do modelo foi informada mais de uma vez.")
        self.named_parameters.sort(key=lambda item: (item.component, item.name))
        return self


class SendMessageRequest(BaseModel):
    content: str | None = None
    type: MessageType = MessageType.text
    attachments: list[dict] = Field(default_factory=list)
    # For internal notes
    is_note: bool = False
    template: WhatsAppTemplateRequest | None = None

    @model_validator(mode="after")
    def template_exclusive(self):
        if self.template and (self.content or self.attachments or self.is_note or self.type != MessageType.text):
            raise ValueError("Envie o modelo em uma mensagem própria.")
        return self


def serialize_message_out(message: Any) -> MessageOut:
    payload = MessageOut.model_validate(message).model_dump()
    payload["attachments"] = [
        _serialize_attachment(attachment, message.workspace_id) for attachment in payload.get("attachments", [])
    ]
    metadata = getattr(message, "metadata_", None) or {}
    payload["sender_name"] = metadata.get("sender_name")
    payload["group_participant_id"] = metadata.get("group_participant_id")
    payload["anonymized"] = metadata.get("privacy_anonymized") is True
    payload["provider_status"] = metadata.get("delivery_status")
    payload["provider_status_updated_at"] = metadata.get("delivery_status_updated_at")
    payload["provider_status_error"] = metadata.get("delivery_status_error")
    return MessageOut.model_validate(payload)


def _serialize_attachment(attachment: dict, workspace_id: uuid.UUID) -> dict:
    item = dict(attachment)
    key = item.get("key")
    bucket = item.get("bucket")
    if key:
        if isinstance(key, str) and key.startswith(f"{workspace_id}/") and bucket in (None, settings.minio_bucket):
            item["url"] = generate_presigned_url(settings.minio_bucket, key)
            item["ready"] = True
        else:
            item.pop("url", None)
            item["ready"] = False
    return item

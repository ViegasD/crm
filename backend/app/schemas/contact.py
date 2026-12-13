import uuid
from datetime import datetime

from pydantic import BaseModel, EmailStr, field_validator

from app.models.enums import ContactStatus, ContactType


class ContactPhoneIn(BaseModel):
    phone: str
    label: str | None = None
    is_primary: bool = False


class ContactEmailIn(BaseModel):
    email: EmailStr
    label: str | None = None
    is_primary: bool = False


class ContactPhoneOut(BaseModel):
    model_config = {"from_attributes": True}

    phone: str
    label: str | None = None
    is_primary: bool


class ContactEmailOut(BaseModel):
    model_config = {"from_attributes": True}

    email: EmailStr
    label: str | None = None
    is_primary: bool


class ContactCreate(BaseModel):
    name: str
    type: ContactType = ContactType.person
    document: str | None = None
    company: str | None = None
    integration_id: str | None = None
    phones: list[ContactPhoneIn] = []
    emails: list[ContactEmailIn] = []

    @field_validator("integration_id")
    @classmethod
    def reserve_channel_identities(cls, identity: str | None) -> str | None:
        if identity and identity.strip().casefold().startswith(("telegram:", "meta-social:")):
            raise ValueError("Essa identidade é atribuída pelo conector de atendimento.")
        return identity


class ContactUpdate(BaseModel):
    name: str | None = None
    status: ContactStatus | None = None
    is_priority: bool | None = None
    company: str | None = None
    document: str | None = None


class ContactOut(BaseModel):
    model_config = {"from_attributes": True}

    id: uuid.UUID
    workspace_id: uuid.UUID
    name: str
    type: ContactType
    status: ContactStatus
    is_priority: bool
    avatar_url: str | None
    company: str | None
    integration_id: str | None
    document: str | None
    phones: list[ContactPhoneOut] = []
    emails: list[ContactEmailOut] = []
    created_at: datetime

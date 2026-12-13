"""Public webchat request and response models."""

from datetime import datetime
import re
from typing import Annotated, Literal
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator


MESSAGE_LIMIT = 2000
DisplayName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100, pattern=r"^[^\x00]*$")]
MessageText = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=MESSAGE_LIMIT, pattern=r"^[^\x00]*$"),
]
Origins = Annotated[list[Annotated[str, StringConstraints(max_length=300)]], Field(min_length=1, max_length=12)]
LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", re.ASCII)
LOOPBACK = {"localhost", "127.0.0.1", "::1"}
LeadField = Literal["email", "phone"]
OpeningKey = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{43}$")]
VisitorEmail = Annotated[str, StringConstraints(strip_whitespace=True, max_length=254, pattern=r"^[^\s@\x00]+@[^\s@\x00]+\.[^\s@\x00]+$")]
VisitorPhone = Annotated[str, StringConstraints(strip_whitespace=True, max_length=30, pattern=r"^\+?[0-9(). -]+$")]


def normalize_origin(value: str) -> str:
    """Produce an exact CSP origin without quoting, paths, or wildcard sources."""
    if not value.isascii() or any(ord(character) <= 32 or ord(character) == 127 for character in value):
        raise ValueError("Informe uma origem HTTPS válida.")
    parsed = urlsplit(value)
    host = parsed.hostname or ""
    if (
        parsed.scheme not in {"https", "http"} or parsed.username is not None or parsed.password is not None
        or parsed.path not in {"", "/"} or "?" in value or "#" in value
        or (parsed.scheme == "http" and host not in LOOPBACK)
        or (host not in LOOPBACK and (len(host) > 253 or "." not in host
                                    or not all(LABEL.fullmatch(label) for label in host.split("."))))
        or (parsed.port is not None and parsed.port == 0)
    ):
        raise ValueError("Informe uma origem HTTPS exata. HTTP é aceito em loopback.")
    authority = f"[{host}]" if host == "::1" else host
    port = parsed.port
    if port is not None and port != (443 if parsed.scheme == "https" else 80):
        authority += f":{port}"
    return f"{parsed.scheme}://{authority}"


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class LeadCaptureSettings(_Input):
    stage_id: UUID
    fields: Annotated[list[LeadField], Field(min_length=1, max_length=2)]

    @field_validator("fields")
    @classmethod
    def unique_fields(cls, fields):
        if len(fields) != len(set(fields)):
            raise ValueError("Selecione cada campo uma vez.")
        return fields


class SiteCreate(_Input):
    channel_account_id: UUID
    display_name: DisplayName
    allowed_origins: Origins
    lead_capture: LeadCaptureSettings | None = None

    @field_validator("allowed_origins")
    @classmethod
    def normalize_origins(cls, origins):
        return list(dict.fromkeys(normalize_origin(origin) for origin in origins))


class SiteUpdate(_Input):
    display_name: DisplayName | None = None
    allowed_origins: Origins | None = None
    active: bool | None = None
    lead_capture: LeadCaptureSettings | None = None

    @field_validator("allowed_origins")
    @classmethod
    def normalize_origins(cls, origins):
        return SiteCreate.normalize_origins(origins) if origins is not None else None


class PublicSite(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    display_name: str
    allowed_origins: list[str]
    lead_capture_fields: list[LeadField] = Field(default_factory=list)


class SiteOut(PublicSite):
    workspace_id: UUID
    channel_account_id: UUID
    active: bool
    widget_path: str
    lead_stage_id: UUID | None = None


class LeadCaptureInput(_Input):
    consent: Annotated[bool, Field(strict=True)]
    email: VisitorEmail | None = None
    phone: VisitorPhone | None = None

    @field_validator("phone")
    @classmethod
    def check_phone(cls, value):
        if value is not None and not 7 <= sum(character.isdecimal() for character in value) <= 15:
            raise ValueError("Informe um telefone válido.")
        return value

    @model_validator(mode="after")
    def has_contact_details(self):
        if not self.consent:
            raise ValueError("Confirme o compartilhamento dos dados de contato.")
        if not (self.email or self.phone):
            raise ValueError("Informe pelo menos um dado de contato.")
        return self


class SessionCreate(_Input):
    name: DisplayName | None = None
    content: MessageText
    opening_key: OpeningKey | None = None
    lead_capture: LeadCaptureInput | None = None

    @model_validator(mode="after")
    def capture_requires_opening_key(self):
        if self.lead_capture is not None and self.opening_key is None:
            raise ValueError("Informe a chave de abertura para registrar dados de contato.")
        return self


class CapturedLeadOut(BaseModel):
    source: Literal["webchat_opening"] = "webchat_opening"
    verification_state: Literal["unverified"] = "unverified"
    fields: dict[LeadField, str]


class CustomerMessage(_Input):
    client_message_id: UUID
    content: MessageText


class PublicMessage(BaseModel):
    id: UUID
    direction: Literal["visitor", "agent"]
    content: str | None
    created_at: datetime
    attachment_name: str | None = None
    attachment_downloadable: bool = False


class Transcript(BaseModel):
    messages: list[PublicMessage]
    closed: bool


class SessionOut(Transcript):
    resume_token: str
    expires_at: datetime

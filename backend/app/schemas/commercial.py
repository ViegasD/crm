"""Requests and responses for the commercial workspace API."""

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints


StageName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
Position = Annotated[int, Field(strict=True, ge=0, le=2**31 - 1)]
CentValue = Annotated[int, Field(strict=True, ge=0, le=2**53 - 1)]
Action = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]
Detail = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]
LossReason = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
Title = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]
LeadOutcome = Literal["open", "won", "lost"]
DemandStatus = Literal["open", "in_progress", "done", "cancelled"]


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class LeadStageCreate(_Input):
    name: StageName
    position: Position = 0
    active: bool = True


class LeadStageUpdate(_Input):
    name: StageName | None = None
    position: Position | None = None
    active: bool | None = None


class LeadStageOut(LeadStageCreate):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    workspace_id: UUID
    created_at: datetime
    updated_at: datetime


class _LeadFields(_Input):
    stage_id: UUID | None = None
    owner_id: UUID | None = None
    interest_value_cents: CentValue | None = None
    next_action: Action | None = None
    next_action_due_at: AwareDatetime | None = None
    quote: Detail | None = None


class LeadCreate(_LeadFields):
    source: StageName = "conversation"


class LeadUpdate(_LeadFields):
    source: StageName | None = None
    outcome: LeadOutcome | None = None
    loss_reason: LossReason | None = None


class _LinkedRecordOut(BaseModel):
    id: UUID
    workspace_id: UUID
    conversation_id: UUID
    contact_id: UUID
    contact_name: str
    owner_id: UUID | None
    created_by_id: UUID | None
    created_at: datetime
    updated_at: datetime


class LeadOut(_LinkedRecordOut):
    stage_id: UUID
    interest_value_cents: int | None
    source: str
    next_action: str | None
    next_action_due_at: datetime | None
    quote: str | None
    outcome: LeadOutcome
    outcome_at: datetime | None
    loss_reason: str | None


class LeadBoardColumn(BaseModel):
    stage_id: UUID
    count: int
    total_cents: str
    leads: list[LeadOut] = Field(default_factory=list)


class LeadConversionOut(BaseModel):
    won: int
    lost: int
    closed: int
    conversion_rate: float | None
    by_stage: list["ConversionGroup"] = Field(default_factory=list)
    by_attribution: list["ConversionGroup"] = Field(default_factory=list)


class ConversionGroup(BaseModel):
    id: str | None
    label: str
    won: int
    lost: int


class LeadStateOut(BaseModel):
    stage_id: UUID
    stage_name: str
    outcome: LeadOutcome


class LeadHistoryOut(BaseModel):
    id: UUID
    previous: LeadStateOut | None
    current: LeadStateOut
    created_at: datetime
    actor_name: str | None


class DemandCreate(_Input):
    title: Title
    description: Detail | None = None
    owner_id: UUID | None = None
    due_at: AwareDatetime | None = None


class KeyedDemandCreate(DemandCreate):
    idempotency_key: UUID


class DemandUpdate(_Input):
    title: Title | None = None
    description: Detail | None = None
    owner_id: UUID | None = None
    due_at: AwareDatetime | None = None
    status: DemandStatus | None = None


class DemandOut(_LinkedRecordOut):
    title: str
    description: str | None
    due_at: datetime | None
    status: DemandStatus


class ConversationDemandOut(DemandOut):
    is_primary: bool


class GroupTaskCreate(_Input):
    request_id: UUID
    source_message_id: UUID
    title: Title
    demand_id: UUID | None = None
    owner_id: UUID | None = None
    due_at: AwareDatetime | None = None


class GroupTaskUpdate(_Input):
    title: Title | None = None
    demand_id: UUID | None = None
    owner_id: UUID | None = None
    due_at: AwareDatetime | None = None
    status: DemandStatus | None = None


class GroupTaskOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    source_message_id: UUID
    participant_id: str | None
    participant_name: str | None
    title: str
    status: DemandStatus
    demand_id: UUID | None
    owner_id: UUID | None
    due_at: datetime | None
    created_by_id: UUID | None
    updated_by_id: UUID | None
    created_at: datetime
    updated_at: datetime

import uuid
from datetime import datetime
from typing import Literal

from pydantic import AliasChoices, BaseModel, Field, StrictBool, field_validator

from app.models.enums import FlowExecStatus, FlowTriggerType


class FlowNodeModel(BaseModel):
    id: str
    type: str
    position: dict
    parameters: dict
    label: str | None = None


class FlowEdgeModel(BaseModel):
    id: str
    source: str
    source_handle: str | None = Field(
        default=None, validation_alias=AliasChoices("source_handle", "sourceHandle"),
    )
    target: str
    target_handle: str | None = Field(
        default=None, validation_alias=AliasChoices("target_handle", "targetHandle"),
    )


class FlowGraphIn(BaseModel):
    version: int
    nodes: list[FlowNodeModel] = Field(max_length=50)
    edges: list[FlowEdgeModel] = Field(max_length=250)


def starter_graph() -> FlowGraphIn:
    return FlowGraphIn(version=1, edges=[], nodes=[
        FlowNodeModel(id="start", type="trigger", label="Início", position={"x": 80, "y": 80}, parameters={}),
    ])


class FlowCreate(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    description: str | None = None
    trigger_type: FlowTriggerType = FlowTriggerType.conversation_created
    channel_account_id: uuid.UUID | None = None
    graph: FlowGraphIn = Field(default_factory=starter_graph, validation_alias=AliasChoices("graph", "nodes_data"))


class FlowUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=255)
    description: str | None = None
    trigger_type: FlowTriggerType | None = None
    channel_account_id: uuid.UUID | None = None
    graph: FlowGraphIn | None = Field(default=None, validation_alias=AliasChoices("graph", "nodes_data"))


class FlowOut(BaseModel):
    model_config = {"from_attributes": True}

    id: uuid.UUID
    workspace_id: uuid.UUID
    name: str
    description: str | None
    trigger_type: FlowTriggerType
    channel_account_id: uuid.UUID | None
    active: bool
    graph: FlowGraphIn = Field(validation_alias="nodes_data")
    version: int
    created_at: datetime
    updated_at: datetime

    @field_validator("graph", mode="before")
    @classmethod
    def open_empty_draft(cls, graph):
        return graph or starter_graph()


class FlowPreviewIn(BaseModel):
    message: str = Field(default="", max_length=4096)
    replies: list[str] = Field(default_factory=list, max_length=50)
    first_message: bool = True
    at: datetime | None = None
    context: dict[Literal["service_operational", "appointment_scheduled", "invoice_paid"], StrictBool | None] = Field(default_factory=dict)


class FlowFollowupOut(BaseModel):
    kind: Literal["appointment", "documents", "billing"]
    status: Literal["demand_created", "queued_for_review", "contact_unavailable"]
    demand_id: uuid.UUID | None = None
    document_request_id: uuid.UUID | None = None
    booking_request_id: uuid.UUID | None = None


class FlowExecutionOut(BaseModel):
    model_config = {"from_attributes": True}

    id: uuid.UUID
    flow_id: uuid.UUID
    conversation_id: uuid.UUID
    status: FlowExecStatus
    current_node_id: str | None
    hop_count: int
    error_message: str | None
    completed_at: datetime | None
    outcome: str | None = None
    followup: FlowFollowupOut | None = None
    created_at: datetime

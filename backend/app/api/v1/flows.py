from datetime import datetime, timezone
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.dependencies import require_roles, require_workspace_member
from app.models.channel import ChannelAccount
from app.models.conversation import Conversation
from app.models.enums import FlowExecStatus
from app.models.flow import Flow, FlowExecution
from app.models.workspace import User
from app.schemas.flow import FlowCreate, FlowExecutionOut, FlowGraphIn, FlowOut, FlowPreviewIn, FlowUpdate
from app.services.conversation_service import conversation_visible_to
from app.services.flow_graph import InvalidFlow, compile_graph, evaluate, trigger_matches
from app.services.shared_whatsapp import enrolled

router = APIRouter(prefix="/workspaces/{workspace_id}/flows", tags=["flows"])
Member = Annotated[User, Depends(require_workspace_member)]
Manager = Annotated[User, Depends(require_roles("owner", "admin", "supervisor"))]
Database = Annotated[AsyncSession, Depends(get_db)]


async def scoped_flow(db, workspace_id, flow_id, *, lock=False):
    query = select(Flow).where(Flow.workspace_id == workspace_id, Flow.id == flow_id)
    flow = await db.scalar(query.with_for_update() if lock else query)
    if flow is None:
        raise HTTPException(404, "Fluxo não encontrado.")
    return flow


async def scoped_channel(db, workspace_id, channel_id):
    if channel_id is None:
        return None
    channel = await db.scalar(select(ChannelAccount).where(
        ChannelAccount.workspace_id == workspace_id, ChannelAccount.id == channel_id,
    ))
    if channel is None:
        raise HTTPException(422, "Selecione um canal desta empresa.")
    return channel


def published_graph(flow):
    try:
        return compile_graph(FlowGraphIn.model_validate(flow.nodes_data), flow.trigger_type)
    except (InvalidFlow, ValueError) as error:
        detail = str(error) if isinstance(error, InvalidFlow) else "O grafo precisa ser configurado no editor."
        raise HTTPException(422, detail) from error


@router.post("", response_model=FlowOut, status_code=201)
async def create_flow(
    workspace_id: UUID,
    body: FlowCreate,
    current_user: Manager,
    db: Database,
):
    await scoped_channel(db, workspace_id, body.channel_account_id)
    flow = Flow(
        workspace_id=workspace_id,
        name=body.name,
        description=body.description,
        trigger_type=body.trigger_type,
        channel_account_id=body.channel_account_id,
        nodes_data=body.graph.model_dump(mode="json"),
        active=False,
    )
    db.add(flow)
    await db.flush()
    return flow


@router.get("", response_model=list[FlowOut])
async def list_flows(
    workspace_id: UUID,
    current_user: Member,
    db: Database,
):
    result = await db.execute(select(Flow).where(Flow.workspace_id == workspace_id))
    return result.scalars().all()


@router.get("/{flow_id}", response_model=FlowOut)
async def get_flow(
    workspace_id: UUID,
    flow_id: UUID,
    current_user: Member,
    db: Database,
):
    return await scoped_flow(db, workspace_id, flow_id)


@router.patch("/{flow_id}", response_model=FlowOut)
async def update_flow(
    workspace_id: UUID,
    flow_id: UUID,
    body: FlowUpdate,
    current_user: Manager,
    db: Database,
):
    flow = await scoped_flow(db, workspace_id, flow_id, lock=True)
    graph_fields = {"graph", "trigger_type", "channel_account_id"}
    if flow.active and body.model_fields_set & graph_fields:
        raise HTTPException(409, "Desative o fluxo antes de alterar sua execução.")
    if "channel_account_id" in body.model_fields_set:
        await scoped_channel(db, workspace_id, body.channel_account_id)
        flow.channel_account_id = body.channel_account_id
    for field in ("name", "description", "trigger_type"):
        value = getattr(body, field)
        if value is not None or (field == "description" and field in body.model_fields_set):
            setattr(flow, field, value)
    if body.graph is not None:
        flow.nodes_data = body.graph.model_dump(mode="json")
        flow.version += 1
    await db.flush()
    await db.refresh(flow)
    return flow


@router.delete("/{flow_id}", status_code=204)
async def delete_flow(
    workspace_id: UUID,
    flow_id: UUID,
    current_user: Manager,
    db: Database,
):
    flow = await scoped_flow(db, workspace_id, flow_id, lock=True)
    existing = await db.scalar(select(FlowExecution.id).where(FlowExecution.flow_id == flow_id).limit(1))
    if flow.active or existing:
        raise HTTPException(409, "Fluxos em uso ou com histórico podem ser desativados.")
    await db.delete(flow)


@router.post("/{flow_id}/activate", response_model=FlowOut)
async def activate_flow(
    workspace_id: UUID,
    flow_id: UUID,
    current_user: Manager,
    db: Database,
):
    flow = await scoped_flow(db, workspace_id, flow_id, lock=True)
    graph = published_graph(flow)
    channel = await scoped_channel(db, workspace_id, flow.channel_account_id)
    if not channel or not channel.enabled:
        raise HTTPException(422, "Selecione um canal habilitado antes de ativar o fluxo.")
    sends_messages = any(
        node.type in {"message", "question", "menu"}
        or (node.type == "request_followup" and (
            (node.parameters["request"] == "documents" and node.parameters.get("document_title"))
            or (node.parameters["request"] == "appointment" and node.parameters.get("booking_service"))
        ))
        for node in graph.nodes.values()
    )
    if sends_messages and not enrolled(channel):
        raise HTTPException(422, "Mensagens automáticas exigem um WhatsApp conectado ao roteador compartilhado.")
    if not flow.active:
        flow.version += 1
        flow.active = True
    await db.flush()
    await db.refresh(flow)
    return flow


@router.post("/{flow_id}/deactivate", response_model=FlowOut)
async def deactivate_flow(
    workspace_id: UUID,
    flow_id: UUID,
    current_user: Manager,
    db: Database,
):
    flow = await scoped_flow(db, workspace_id, flow_id, lock=True)
    flow.active = False
    await db.execute(update(FlowExecution).where(
        FlowExecution.flow_id == flow_id, FlowExecution.workspace_id == workspace_id,
        FlowExecution.status == FlowExecStatus.waiting_input,
    ).values(status=FlowExecStatus.cancelled, completed_at=datetime.now(timezone.utc)))
    await db.flush()
    await db.refresh(flow)
    return flow


@router.post("/{flow_id}/preview")
async def preview_flow(workspace_id: UUID, flow_id: UUID, body: FlowPreviewIn, current_user: Manager, db: Database):
    flow = await scoped_flow(db, workspace_id, flow_id)
    graph = published_graph(flow)
    if not trigger_matches(flow.trigger_type, graph.nodes[graph.start].parameters, body.message, body.first_message):
        return {"status": "no_match", "steps": []}
    at = body.at or datetime.now(timezone.utc)
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    segment = evaluate(graph, message=body.message, at=at, observations=body.context)
    steps = list(segment["steps"])
    for reply in body.replies:
        if segment["status"] != "waiting_input":
            break
        segment = evaluate(graph, message=reply, at=at, current=steps[-1]["id"], resuming=True, observations=body.context)
        steps.extend(segment["steps"])
    return {"status": segment["status"], "steps": steps}


@router.get("/{flow_id}/executions", response_model=list[FlowExecutionOut])
async def list_executions(workspace_id: UUID, flow_id: UUID, current_user: Manager, db: Database):
    await scoped_flow(db, workspace_id, flow_id)
    rows = await db.scalars(select(FlowExecution).join(
        Conversation, (Conversation.id == FlowExecution.conversation_id)
        & (Conversation.workspace_id == FlowExecution.workspace_id),
    ).where(
        FlowExecution.workspace_id == workspace_id, FlowExecution.flow_id == flow_id,
        conversation_visible_to(current_user.id),
    ).order_by(FlowExecution.created_at.desc(), FlowExecution.id).limit(100))
    return [
        FlowExecutionOut.model_validate({
            **vars(row), "outcome": row.variables.get("outcome"), "followup": row.variables.get("followup"),
        })
        for row in rows
    ]

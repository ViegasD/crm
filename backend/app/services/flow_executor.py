"""Advance a flow inside the inbound transaction. Provider effects go to the outbox."""

from datetime import datetime, timedelta, timezone
import logging
from types import SimpleNamespace
from uuid import UUID, uuid5

from fastapi import HTTPException
from sqlalchemy import case, select
from sqlalchemy.dialects.postgresql import insert

from app.models.commercial import Demand
from app.models.conversation import Conversation, ConversationEvent, Message
from app.models.service_operations import ServiceOperationEvent
from app.models.enums import ConvEventType, FlowExecStatus, FlowTriggerType, MessageType
from app.models.flow import Flow, FlowExecution
from app.schemas.flow import FlowGraphIn
from app.services.flow_graph import LIVE_TRIGGERS, compile_graph, evaluate, trigger_matches
from app.services.service_operations import eligible_flow_contact, flow_observations
from app.services.shared_whatsapp import enrolled, queue_message
from app.services.sla_service import assign_conversation_if_needed


logger = logging.getLogger(__name__)
EXECUTION_NAMESPACE = UUID("066e3763-a0b3-4161-8e51-56ec44f89d1d")
FOLLOWUP_NAMESPACE = UUID("4266e361-8bf3-4519-b827-703d8d369bc2")


def finish(conversation, execution, status, now, outcome):
    conversation.active_flow_execution_id = None
    execution.completed_at = now
    execution.status = status
    execution.variables = {**execution.variables, "outcome": outcome}


def provider_message_time(event, now):
    try:
        received = datetime.fromisoformat(event.timestamp)
        if received.tzinfo and received <= now + timedelta(minutes=5):
            return min(received, now)
    except (ValueError, TypeError):
        pass
    return None


async def handoff(db, conversation, execution, reason):
    await assign_conversation_if_needed(db, conversation, method="flow_handoff")
    db.add(ConversationEvent(
        workspace_id=conversation.workspace_id,
        conversation_id=conversation.id,
        type=ConvEventType.bot_handed_off,
        actor_type="system",
        payload={"execution_id": str(execution.id), "reason": reason},
    ))
    if conversation.assignee_id:
        execution.variables = {**execution.variables, "handoff_assignee_id": str(conversation.assignee_id)}
        return "agent_assigned"
    return "awaiting_agent"


async def run_message_received_flows(db, channel, conversation, message, *, first_message, event):
    now = datetime.now(timezone.utc)
    run_id = uuid5(EXECUTION_NAMESPACE, str(message.id))
    if await db.get(FlowExecution, run_id):
        return True

    scoped_flows = select(Flow).where(
        Flow.workspace_id == conversation.workspace_id,
        Flow.channel_account_id == conversation.channel_account_id,
        Flow.active.is_(True),
    )
    execution = None
    if conversation.active_flow_execution_id:
        execution = await db.scalar(select(FlowExecution).where(
            FlowExecution.id == conversation.active_flow_execution_id,
            FlowExecution.workspace_id == conversation.workspace_id,
            FlowExecution.conversation_id == conversation.id,
            FlowExecution.status == FlowExecStatus.waiting_input,
        ))
        if execution is None:
            conversation.active_flow_execution_id = None
    if conversation.assignee_id or conversation.first_replied_at or conversation.is_private:
        if execution is not None:
            finish(conversation, execution, FlowExecStatus.cancelled, now, "human_took_over")
        return False
    if execution is not None:
        flow = await db.scalar(scoped_flows.where(Flow.id == execution.flow_id).with_for_update(read=True))
        if flow is None:
            conversation.active_flow_execution_id = None
            return False
        if now - execution.updated_at >= timedelta(days=1):
            finish(conversation, execution, FlowExecStatus.cancelled, now, "answer_timed_out")
            return False
        if str(message.id) == execution.variables.get("last_message_id"):
            return True
        if message.type != MessageType.text or not (message.content or "").strip():
            return True
        prompt_id = execution.variables.get("prompt_message_id")
        prompt = await db.get(Message, UUID(prompt_id)) if prompt_id else None
        if prompt and prompt.provider_status == "queued":
            return True
        if not prompt or prompt.provider_status not in {"sent", "delivered", "read"}:
            execution.error_message = "O WhatsApp não confirmou a pergunta anterior do fluxo."
            outcome = await handoff(db, conversation, execution, execution.error_message)
            finish(conversation, execution, FlowExecStatus.error, now, outcome)
            return True
        reply_at = provider_message_time(event, now)
        confirmed_at = prompt.metadata_.get("shared_whatsapp", {}).get("confirmed_at")
        if reply_at is None or (confirmed_at is not None and int(reply_at.timestamp()) < confirmed_at):
            return True
        candidates = [flow]
    else:
        already_handed_off = await db.scalar(select(FlowExecution.id).where(
            FlowExecution.workspace_id == conversation.workspace_id,
            FlowExecution.conversation_id == conversation.id,
            FlowExecution.variables["outcome"].as_string().in_(("agent_assigned", "awaiting_agent")),
        ).limit(1))
        if already_handed_off:
            return False
        candidates = (await db.scalars(scoped_flows.where(Flow.trigger_type.in_(LIVE_TRIGGERS)).order_by(
            case(
                (Flow.trigger_type == FlowTriggerType.keyword_match, 0),
                (Flow.trigger_type == FlowTriggerType.conversation_created, 1),
                else_=2,
            ),
            Flow.created_at, Flow.id,
        ).with_for_update(read=True))).all()

    for flow in candidates:
        try:
            graph = compile_graph(FlowGraphIn.model_validate(flow.nodes_data), flow.trigger_type)
        except ValueError:
            logger.warning("Ignoring invalid active CRM flow %s", flow.id)
            if execution is not None:
                finish(conversation, execution, FlowExecStatus.error, now, "invalid_graph")
                execution.error_message = "O fluxo precisa ser revisto antes de continuar."
            continue
        if execution is not None or trigger_matches(
            flow.trigger_type, graph.nodes[graph.start].parameters, message.content, first_message,
        ):
            break
    else:
        return False

    resuming = execution is not None
    if execution is None:
        execution = FlowExecution(
            id=run_id, workspace_id=flow.workspace_id, flow_id=flow.id,
            conversation_id=conversation.id, variables={}, hop_count=0,
        )
        db.add(execution)
        await db.flush()
    from app.services.billing_flow import PAYMENT_FIELD, observe_payment

    keys = {node.parameters["field"] for node in graph.nodes.values() if node.type == "context_check"}
    observations = await flow_observations(db, conversation, keys - {PAYMENT_FIELD})
    inputs = dict(message=message.content, at=now, current=execution.current_node_id,
                  resuming=resuming, observations=observations)
    segment = evaluate(graph, **inputs)
    payment = None
    if any(step.get("consulted_field") == PAYMENT_FIELD for step in segment["steps"]):
        payment = await observe_payment(db, conversation, channel, event.contact_phone)
        if payment is not None:
            observations[PAYMENT_FIELD] = payment["paid"]
            segment = evaluate(graph, **inputs)
    steps = segment["steps"]
    execution.current_node_id = steps[-1]["id"]
    execution.hop_count += len(steps)
    execution.variables = {
        **execution.variables,
        "last_message_id": str(message.id),
        "trace": [*execution.variables.get("trace", []), *[
            {key: step[key] for key in ("id", "type", "branch") if key in step} for step in steps
        ]],
        "answers": {**execution.variables.get("answers", {}), **segment["captured"]},
        "flow_version": flow.version,
    }

    response = "\n\n".join(step["text"] for step in steps if step.get("text"))
    if response:
        try:
            received_at = provider_message_time(event, now)
            if received_at is None or not enrolled(channel):
                raise ValueError
            automation = {
                "window_until": int((received_at + timedelta(days=1)).timestamp()),
                "recipient": event.contact_phone,
                "execution_id": str(execution.id),
                "context_observations": {
                    step["consulted_field"]: observations[step["consulted_field"]]
                    for step in steps if step.get("consulted_field") not in (None, PAYMENT_FIELD)
                },
                "payment_context": payment,
            }
            async with db.begin_nested():
                reply = await queue_message(
                    db, channel, conversation, channel.id,
                    SimpleNamespace(type=MessageType.text, content=response, attachments=[]),
                    key=f"flow:{execution.id}:{steps[-1]['id']}", automation=automation,
                )
        except (TypeError, ValueError, HTTPException):
            execution.error_message = "A resposta automática não pôde entrar na fila."
            outcome = await handoff(db, conversation, execution, execution.error_message)
            finish(conversation, execution, FlowExecStatus.error, now, outcome)
            return True

    if segment["status"] == "waiting_input":
        execution.variables = {**execution.variables, "prompt_message_id": str(reply.id)}
        execution.status = FlowExecStatus.waiting_input
        conversation.active_flow_execution_id = execution.id
        return True
    outcome = "finished"
    if steps[-1]["type"] in {"assign_agent", "request_followup"}:
        terminal = steps[-1]
        if terminal["type"] == "request_followup":
            await record_followup_request(db, conversation, execution, message, terminal)
        outcome = await handoff(db, conversation, execution, terminal["reason"])
    finish(conversation, execution, FlowExecStatus.completed, now, outcome)
    return True


async def record_followup_request(db, conversation, execution, message, step):
    status = "queued_for_review"
    demand_id = None
    doc = booking = None
    title = step.get("document_title")
    booking_service = step.get("booking_service")
    if title or booking_service:
        from app.services.webchat_continuity import _pin_contact

        if not await _pin_contact(db, conversation.workspace_id, conversation.contact_id):
            title = booking_service = None
    if await eligible_flow_contact(db, conversation):
        # Manual creation also locks this protocol before choosing its primary demand.
        await db.scalar(select(Conversation.id).where(
            Conversation.workspace_id == conversation.workspace_id, Conversation.id == conversation.id,
        ).with_for_update())
        primary = await db.scalar(select(Demand.id).where(
            Demand.workspace_id == conversation.workspace_id, Demand.conversation_id == conversation.id,
            Demand.is_primary.is_(True),
        ))
        demand_id = await db.scalar(insert(Demand).values(
            id=uuid5(FOLLOWUP_NAMESPACE, str(execution.id)),
            workspace_id=conversation.workspace_id, conversation_id=conversation.id, is_primary=primary is None,
            title=step["reason"],
            description=f"Documento solicitado: {title}." if title else
            "Pedido recebido no fluxo de atendimento. Confira a conversa para dar andamento.",
            status="open",
        ).on_conflict_do_nothing(index_elements=[Demand.id]).returning(Demand.id))
        if demand_id is not None:
            status = "demand_created"
            if title:
                from app.services.document_requests import create

                doc = await create(db, conversation, execution, demand_id, title)
            elif booking_service:
                from app.services.service_booking import create

                booking = await create(db, conversation, execution, demand_id, booking_service)
        db.add(ServiceOperationEvent(
            workspace_id=conversation.workspace_id,
            conversation_id=conversation.id,
            contact_id=conversation.contact_id, resource_id=demand_id or execution.id,
            source="flow_request", action=f"flow_request_{step['request']}",
            result={"title": step["reason"], "status": status, "execution_id": str(execution.id),
                    "source_message_id": str(message.id),
                    **({"document_request_id": str(doc.id)} if doc else {}),
                    **({"booking_request_id": str(booking.id)} if booking else {})},
        ))
    else:
        status = "contact_unavailable"
    execution.variables = {**execution.variables, "followup": {
        "kind": step["request"], "status": status, "demand_id": str(demand_id) if demand_id else None,
        "document_request_id": str(doc.id) if doc else None,
        **({"booking_request_id": str(booking.id)} if booking else {}),
    }}


async def record_automatic_delivery_failure(db, message, execution_id):
    conversation = await db.get(Conversation, message.conversation_id, with_for_update=True)
    if not conversation or conversation.workspace_id != message.workspace_id:
        return
    execution = await db.scalar(select(FlowExecution).where(
        FlowExecution.id == execution_id, FlowExecution.conversation_id == conversation.id,
        FlowExecution.workspace_id == conversation.workspace_id,
        FlowExecution.status.in_((FlowExecStatus.waiting_input, FlowExecStatus.completed)),
    ))
    if execution is None or (conversation.active_flow_execution_id not in (None, execution.id)):
        return
    # A run can end with a bot message and an already recorded handoff.
    outcome = execution.variables.get("outcome")
    execution.error_message = message.metadata_.get("delivery_status_error") or "O WhatsApp não confirmou a resposta automática."
    if not conversation.first_replied_at and not conversation.assignee_id and outcome != "awaiting_agent":
        outcome = await handoff(db, conversation, execution, execution.error_message)
    finish(conversation, execution, FlowExecStatus.error, datetime.now(timezone.utc), outcome or "delivery_failed")

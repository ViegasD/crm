"""Workspace attendance metrics from stored messages and operational events."""

from datetime import datetime, timedelta, timezone
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from sqlalchemy import String, and_, cast, extract, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.dependencies import require_roles
from app.models.catalog import ServiceReason
from app.models.channel import ChannelAccount
from app.models.conversation import Conversation, ConversationEvent, Message
from app.models.enums import ConvEventType, MessageOrigin, SenderType, WebhookEventStatus
from app.models.flow import Flow, FlowExecution
from app.models.sla import ConversationAssignment, SlaEvent
from app.models.stage9_extras import CsatSurvey
from app.models.webhook import WebhookEvent
from app.models.workspace import Sector, User, UserWorkspaceMembership
from app.services import assist_usage


router = APIRouter(prefix="/workspaces/{workspace_id}/reports", tags=["reports"])
RESOLUTIONS = (ConvEventType.resolved, ConvEventType.auto_resolved)
REOPENINGS = (ConvEventType.reopened, ConvEventType.auto_reopened)
WORKSPACE_TZ = "America/Sao_Paulo"


async def group_counts(db, query, key, label):
    count = func.count()
    rows = await db.execute(
        query.with_only_columns(key, label, count, maintain_column_froms=True)
        .group_by(key, label).order_by(count.desc(), label).limit(50)
    )
    return [{"id": uid, "label": name, "count": total} for uid, name, total in rows]


@router.get("/attendance")
async def attendance_report(
    workspace_id: UUID,
    current_user: Annotated[User, Depends(require_roles("owner", "admin", "supervisor"))],
    db: Annotated[AsyncSession, Depends(get_db)],
    days: Annotated[int, Query(ge=1, le=90)] = 30,
):
    now = datetime.now(timezone.utc)
    since = now - timedelta(days=days)
    opened = select(Conversation).where(
        Conversation.workspace_id == workspace_id, Conversation.created_at.between(since, now),
    )
    cohort = opened.with_only_columns(Conversation.id, Conversation.created_at).cte("opened")
    arrivals = (select(Message.conversation_id, func.min(Message.created_at).label("received"))
        .join(cohort, cohort.c.id == Message.conversation_id)
        .where(Message.workspace_id == workspace_id, Message.sender_type == SenderType.contact)
        .group_by(Message.conversation_id).cte("first_inbound"))
    responses = (select(Message.conversation_id, func.min(Message.created_at - arrivals.c.received).label("delay"))
        .join(arrivals, arrivals.c.conversation_id == Message.conversation_id)
        .where(
            Message.workspace_id == workspace_id, Message.sender_type == SenderType.agent,
            Message.origin.in_((MessageOrigin.crm_agent, MessageOrigin.whatsapp_business_app)),
            Message.created_at >= arrivals.c.received,
            or_(Message.metadata_["delivery_status"].as_string().is_(None),
                Message.metadata_["delivery_status"].as_string().in_(("sent", "delivered", "read"))),
        ).group_by(Message.conversation_id).cte("first_human_replies"))
    reply_count, reply_seconds = (await db.execute(select(
        func.count(), func.avg(extract("epoch", responses.c.delay)),
    ))).one()

    events = ConversationEvent
    resolutions = (select(events.conversation_id, func.min(events.created_at - cohort.c.created_at).label("elapsed"))
        .join(cohort, cohort.c.id == events.conversation_id)
        .where(events.workspace_id == workspace_id, events.type.in_(RESOLUTIONS), events.created_at <= now)
        .group_by(events.conversation_id).cte("first_resolutions"))
    resolution_count, resolution_seconds = (await db.execute(select(
        func.count(), func.avg(extract("epoch", resolutions.c.elapsed)),
    ))).one()
    event_period = select(events).where(events.workspace_id == workspace_id, events.created_at.between(since, now))
    resolved_events, reopen_events, handoffs = (await db.execute(
        event_period.with_only_columns(
            func.count().filter(events.type.in_(RESOLUTIONS)),
            func.count().filter(events.type.in_(REOPENINGS)),
            func.count().filter(events.type == ConvEventType.bot_handed_off),
            maintain_column_froms=True,
        ),
    )).one()
    scores = select(func.count(CsatSurvey.score), func.avg(CsatSurvey.score)).where(
        CsatSurvey.workspace_id == workspace_id, CsatSurvey.responded_at.between(since, now),
    )
    csat_count, csat_avg = (await db.execute(scores)).one()
    breaches = await db.scalar(select(func.count()).select_from(SlaEvent).where(
        SlaEvent.workspace_id == workspace_id, SlaEvent.violated_at.between(since, now),
    ))
    channels = await group_counts(db, opened.join(ChannelAccount, and_(
        ChannelAccount.id == Conversation.channel_account_id, ChannelAccount.workspace_id == workspace_id,
    )), ChannelAccount.id, ChannelAccount.display_name)
    sectors = await group_counts(db, opened.outerjoin(Sector, and_(
        Sector.id == Conversation.sector_id, Sector.workspace_id == workspace_id,
    )), Sector.id, func.coalesce(Sector.name, "Sem setor"))
    reason = ServiceReason
    reasons = await group_counts(db, event_period.where(events.type.in_(RESOLUTIONS)).outerjoin(reason, and_(
        cast(reason.id, String) == events.payload["service_reason_id"].as_string(), reason.workspace_id == workspace_id,
    )), reason.id, func.coalesce(reason.label, "Sem motivo registrado"))
    assignment = ConversationAssignment
    agents = await group_counts(db, select(assignment).join(User, User.id == assignment.user_id)
        .join(UserWorkspaceMembership, and_(UserWorkspaceMembership.user_id == User.id,
                                           UserWorkspaceMembership.workspace_id == workspace_id))
        .where(assignment.workspace_id == workspace_id, assignment.assigned_at.between(since, now)),
        User.id, User.name)
    hour = extract("hour", func.timezone(WORKSPACE_TZ, Conversation.created_at))
    counts_by_hour = dict((await db.execute(opened.with_only_columns(hour, func.count()).group_by(hour))).all())
    flow_runs = (await db.execute(select(Flow.name, FlowExecution.status, func.count())
        .join(Flow, and_(Flow.id == FlowExecution.flow_id, Flow.workspace_id == workspace_id))
        .where(FlowExecution.workspace_id == workspace_id, FlowExecution.created_at.between(since, now))
        .group_by(Flow.id, Flow.name, FlowExecution.status).order_by(Flow.name, FlowExecution.status).limit(100))).all()
    connector_issues = (await db.execute(select(
        WebhookEvent.provider,
        func.count().filter(WebhookEvent.status == WebhookEventStatus.failed),
        func.count().filter(WebhookEvent.status == WebhookEventStatus.dead_letter),
    ).where(
        WebhookEvent.workspace_id == workspace_id, WebhookEvent.created_at.between(since, now),
        WebhookEvent.status.in_((WebhookEventStatus.failed, WebhookEventStatus.dead_letter)),
    ).group_by(WebhookEvent.provider).order_by(func.count().desc(), WebhookEvent.provider).limit(20))).all()
    return {
        "since": since, "until": now, "timezone": WORKSPACE_TZ,
        "connector_issues": [{"provider": provider, "failed": failed, "dead_letter": dead}
                             for provider, failed, dead in connector_issues],
        "opened": sum(counts_by_hour.values()),
        "resolved_events": resolved_events, "reopen_events": reopen_events,
        "human_responses": reply_count, "first_human_response_seconds": round(reply_seconds) if reply_seconds is not None else None,
        "first_resolutions": resolution_count,
        "first_resolution_seconds": round(resolution_seconds) if resolution_seconds is not None else None,
        "csat": {"responses": csat_count, "average": round(csat_avg, 2) if csat_avg is not None else None},
        "sla_breaches": breaches, "handoffs": handoffs,
        "channels": channels, "sectors": sectors, "reasons": reasons, "agents": agents,
        "hours": [counts_by_hour.get(hour, 0) for hour in range(24)],
        "flows": [{"name": name, "status": status, "count": count} for name, status, count in flow_runs],
        "assistant": await assist_usage.rollup(db, workspace_id, since, until=now),
    }

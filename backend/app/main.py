import asyncio
from contextlib import asynccontextmanager, suppress

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.v1 import (
    assist,
    assist_media,
    auth,
    canned_responses,
    campaigns,
    catalog,
    channel_accounts,
    commercial,
    contacts,
    contact_identity,
    conversation_policies,
    customer_billing,
    conversations,
    flows,
    labels,
    macros,
    media,
    messages,
    meta_social,
    operational_notifications,
    sectors,
    shared_whatsapp,
    sla,
    users,
    public,
    privacy,
    reports,
    reputation,
    service_operations,
    stage9_extras,
    telegram,
    two_factor,
    webchat,
    webchat_continuity,
    webhook_events,
    webhook_ops,
    whatsapp_signup,
    workspaces,
)
from app.core.config import settings
from app.core.redis import close_redis, get_redis
from app.services.invoice_cadence import run_scheduler
from app.services.privacy_attachments import run_purges
from app.services.shared_whatsapp import broker_config, run_sender
from app.services.social_media import run_downloads
from app.webhooks.whatsapp import evolution as evolution_webhook
from app.webhooks.whatsapp import meta as meta_webhook
from app.websocket.handlers import router as ws_router
from app.websocket.relay import run_event_relay


@asynccontextmanager
async def lifespan(app: FastAPI):
    # startup
    await get_redis()
    workers = [asyncio.create_task(run_downloads()), asyncio.create_task(run_purges()),
               asyncio.create_task(run_event_relay())]
    if broker_config():
        workers.extend((asyncio.create_task(run_sender()), asyncio.create_task(run_scheduler())))
    try:
        yield
    finally:
        for worker in workers:
            worker.cancel()
        for worker in workers:
            with suppress(asyncio.CancelledError):
                await worker
        await close_redis()


app = FastAPI(title="CRM API", version="0.1.0", lifespan=lifespan)

cors_allowed_origins = [origin.strip() for origin in settings.cors_allowed_origins.split(",") if origin.strip()]

app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_allowed_origins,
    allow_origin_regex=r"^https?://(?:localhost|127\.0\.0\.1|\d{1,3}(?:\.\d{1,3}){3}):3000$",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ── Auth / User
app.include_router(auth.router, prefix="/api/v1")
app.include_router(two_factor.router, prefix="/api/v1")
app.include_router(users.router, prefix="/api/v1")

# ── Workspaces & sub-resources
app.include_router(workspaces.router, prefix="/api/v1")
app.include_router(sectors.router, prefix="/api/v1")
app.include_router(channel_accounts.router, prefix="/api/v1")
app.include_router(whatsapp_signup.router, prefix="/api/v1")
app.include_router(contacts.router, prefix="/api/v1")
app.include_router(contact_identity.router, prefix="/api/v1")
app.include_router(commercial.router, prefix="/api/v1")
app.include_router(campaigns.router, prefix="/api/v1")
app.include_router(assist.router, prefix="/api/v1")
app.include_router(assist_media.router, prefix="/api/v1")
app.include_router(privacy.router, prefix="/api/v1")
app.include_router(customer_billing.router, prefix="/api/v1")
app.include_router(customer_billing.webhook_router, prefix="/api/v1")
app.include_router(webchat.router, prefix="/api/v1")
app.include_router(telegram.router, prefix="/api/v1")
app.include_router(meta_social.router, prefix="/api/v1")
app.include_router(operational_notifications.router, prefix="/api/v1")
app.include_router(reputation.router, prefix="/api/v1")
app.include_router(service_operations.router, prefix="/api/v1")
app.include_router(webchat_continuity.router, prefix="/api/v1")
app.include_router(conversations.router, prefix="/api/v1")
app.include_router(conversation_policies.router, prefix="/api/v1")
app.include_router(messages.router, prefix="/api/v1")
app.include_router(shared_whatsapp.router, prefix="/api/v1")
app.include_router(labels.router, prefix="/api/v1")
app.include_router(canned_responses.router, prefix="/api/v1")
app.include_router(macros.router, prefix="/api/v1")
app.include_router(catalog.router, prefix="/api/v1")
app.include_router(webhook_events.router, prefix="/api/v1")
app.include_router(webhook_ops.router, prefix="/api/v1")
app.include_router(stage9_extras.router, prefix="/api/v1")
app.include_router(public.router, prefix="/api/v1")
app.include_router(flows.router, prefix="/api/v1")
app.include_router(reports.router, prefix="/api/v1")
app.include_router(sla.router, prefix="/api/v1")

# ── Media
app.include_router(media.router, prefix="/api/v1")

# ── Webhooks
app.include_router(meta_webhook.router)
app.include_router(evolution_webhook.router)

# ── WebSocket
app.include_router(ws_router)


@app.get("/health")
async def health():
    return {"status": "ok"}

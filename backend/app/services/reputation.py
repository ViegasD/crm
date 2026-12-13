"""Reputation persistence and the official Google Business Profile v4 transport."""

import asyncio
import base64
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import re
from urllib.parse import urlsplit
from uuid import UUID

from cryptography.exceptions import InvalidTag
from fastapi import HTTPException
import httpx
from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.encryption import decrypt_payload, encrypt_payload
from app.models.assist import AssistSettings
from app.models.audit import SecurityAuditLog
from app.models.reputation import ReputationGoogleLocation, ReputationReply, ReputationReview
from app.models.workspace import User
from app.services import assist, assist_usage


GOOGLE = "google_business"
RECLAME_AQUI = "reclame_aqui"
OFFICIAL = "official_api"
MANUAL = "manual"
PROVIDER_CONSOLES = {
    GOOGLE: "https://business.google.com/",
    RECLAME_AQUI: "https://www.reclameaqui.com.br/login/empresa/",
}
GOOGLE_API = "https://mybusiness.googleapis.com/v4"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_SCOPE = "https://www.googleapis.com/auth/business.manage"
GOOGLE_REPLY_LIMIT = 4096
DRAFT_EDITABLE_STATUSES = frozenset({"draft", "approved", "failed"})
ASSIST_REVIEW_LIMIT = 1200
ASSIST_REPLY_LIMIT = 1200
ASSIST_REQUESTS_PER_MINUTE = 12
ASSIST_ACTION = "reputation.assist_requested"
PUBLISH_RECHECK_AFTER = timedelta(seconds=45)
STARS = {"ONE": 1, "TWO": 2, "THREE": 3, "FOUR": 4, "FIVE": 5}
REVIEW_ID = re.compile(r"[A-Za-z0-9_-]{1,510}={0,2}")
REVIEW_WITH_REPLY = select(ReputationReview, ReputationReply).outerjoin(
    ReputationReply,
    (ReputationReply.workspace_id == ReputationReview.workspace_id)
    & (ReputationReply.review_id == ReputationReview.id),
)


def source_link_allowed(provider: str, url: str) -> bool:
    if "\\" in url or any(char.isspace() or ord(char) < 32 for char in url):
        return False
    try:
        parts = urlsplit(url)
        if parts.scheme != "https" or parts.netloc.lower() != parts.hostname:
            return False
    except ValueError:
        return False
    if provider == RECLAME_AQUI:
        return parts.hostname in {"reclameaqui.com.br", "www.reclameaqui.com.br"} and parts.path not in {"", "/"}
    if parts.hostname in {"www.google.com", "google.com", "www.google.com.br", "google.com.br"}:
        return parts.path == "/maps" or parts.path.startswith("/maps/")
    return parts.hostname in {"maps.google.com", "maps.app.goo.gl", "g.page", "business.google.com"}


def audit(
    db: AsyncSession, workspace_id: UUID, actor_id: UUID, event: str,
    review_id: UUID | None = None, *, location_id: str | None = None,
    company_id: str | None = None, revision: UUID | None = None, provider_interaction_id: str | None = None,
):
    context = {}
    if location_id is not None:
        context["location_id"] = location_id
    if company_id is not None:
        context["company_id"] = company_id
    if revision is not None:
        context["revision"] = str(revision)
    if provider_interaction_id is not None:
        context["provider_interaction_id"] = provider_interaction_id
    db.add(SecurityAuditLog(
        workspace_id=workspace_id, user_id=actor_id, action=f"reputation.{event}",
        target_type="reputation_review" if review_id else "reputation_google_location", target_id=review_id,
        new_value=context or None,
    ))


async def get_review(db: AsyncSession, workspace_id: UUID, review_id: UUID, *, lock: bool = False):
    query = REVIEW_WITH_REPLY.where(ReputationReview.workspace_id == workspace_id, ReputationReview.id == review_id)
    if lock:
        # Serialize transitions on the parent, including creation before a reply row exists.
        locked_id = await db.scalar(
            select(ReputationReview.id).where(
                ReputationReview.workspace_id == workspace_id, ReputationReview.id == review_id,
            ).with_for_update()
        )
        if locked_id is None:
            raise HTTPException(404, "Avaliação não encontrada.")
        query = query.execution_options(populate_existing=True)
    row = (await db.execute(query)).one_or_none()
    if row is None:
        raise HTTPException(404, "Avaliação não encontrada.")
    review, reply = row
    return review, reply


def review_excerpt(content: str | None, names: tuple[str | None, ...]) -> str:
    if not content or not content.strip() or "\x00" in content:
        raise HTTPException(422, "A avaliação precisa ter texto para gerar uma sugestão.")
    # Mask before truncating so the excerpt cannot end in a partial identifier.
    return assist.redact(content.strip(), names)[:ASSIST_REVIEW_LIMIT]


async def reserve_assist(db: AsyncSession, review: ReputationReview, actor_id: UUID) -> SecurityAuditLog:
    workspace_id = review.workspace_id
    await db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:scope, 0))"),
                     {"scope": f"reputation-assist:{workspace_id}"})
    policy = await db.get(AssistSettings, workspace_id)
    if not policy or not policy.enabled:
        raise HTTPException(409, "Habilite o assistente nas configurações da empresa.")
    model = assist.effective_model(policy.model)
    if model not in assist.models():
        raise HTTPException(409, "O modelo do assistente está indisponível.")

    now = datetime.now(timezone.utc)
    recent = await db.scalar(select(func.count()).select_from(SecurityAuditLog).where(
        SecurityAuditLog.workspace_id == workspace_id, SecurityAuditLog.action == ASSIST_ACTION,
        SecurityAuditLog.created_at > now - timedelta(minutes=1),
    ))
    if recent >= ASSIST_REQUESTS_PER_MINUTE:
        raise HTTPException(429, "Limite de sugestões atingido. Aguarde um minuto e tente novamente.")

    run = SecurityAuditLog(
        workspace_id=workspace_id, user_id=actor_id, action=ASSIST_ACTION, created_at=now,
        target_type="reputation_review", target_id=review.id,
        new_value={"kind": assist.REPUTATION_REPLY, "model": model, "status": "started"},
    )
    db.add(run)
    await db.commit()
    return run


async def suggest_reply(db: AsyncSession, review: ReputationReview, reply: ReputationReply | None, actor: User) -> str:
    if reply and reply.status not in DRAFT_EDITABLE_STATUSES:
        raise HTTPException(409, "A resposta já foi encaminhada para publicação.")

    location = None
    hugme = review.source == OFFICIAL and review.provider == RECLAME_AQUI
    if review.source == MANUAL and review.provider in PROVIDER_CONSOLES:
        content = review.content if review.content and review.content.strip() else review.title
        names = (review.author_name, actor.name)
        excerpt = review_excerpt(content, names)
    elif review.source == OFFICIAL and review.provider == GOOGLE:
        location = await google_location(db, review.workspace_id, review.source_account)
    elif not hugme:
        raise HTTPException(409, "A fonte da avaliação não permite gerar sugestões.")

    run = await reserve_assist(db, review, actor.id)
    metadata = run.new_value
    model = metadata["model"]
    try:
        if location is not None:
            live = await fetch_google_review(review, location)
            if live.reply is not None:
                raise HTTPException(409, "A avaliação já tem resposta no Google.")
            names = (live.author_name, actor.name)
            excerpt = review_excerpt(live.content, names)
        elif hugme:
            from app.services import reclame_aqui

            try:
                complaint = await reclame_aqui.fetch_complaint(db, review)
            except reclame_aqui.HugMeError as error:
                raise HTTPException(error.status, "Não foi possível consultar esta reclamação.") from None
            if complaint.status_id != 5:
                raise HTTPException(409, "A sugestão está disponível para reclamações sem resposta.")
            names = (complaint.author_name, actor.name)
            excerpt = review_excerpt(complaint.content or complaint.title, names)
        try:
            async with asyncio.timeout(30):
                proposal, _, usage = await assist.generate(
                    model, assist.REPUTATION_REPLY, [{"role": "review", "text": excerpt}], [],
                )
        except TimeoutError:
            raise HTTPException(504, "O assistente demorou para responder. Tente novamente.") from None
        measured = assist_usage.measured_fields(model, assist.REPUTATION_REPLY, usage)
        metadata = {**metadata, **{
            key: str(value) if key == "estimated_cost_usd" else value
            for key, value in measured.items() if value is not None
        }}
        proposal = assist.redact(proposal, names).strip()
        if (
            not proposal or len(proposal) > ASSIST_REPLY_LIMIT or "\x00" in proposal
            or (review.provider == GOOGLE and len(proposal.encode("utf-8")) > GOOGLE_REPLY_LIMIT)
        ):
            raise HTTPException(502, "O assistente retornou uma sugestão inválida. Tente novamente.")
    except (GoogleError, HTTPException):
        run.new_value = {**metadata, "status": "failed"}
        await db.commit()
        raise

    run.new_value = {**metadata, "status": "completed"}
    await db.commit()
    return proposal


async def insert_reviews(db: AsyncSession, values: list[dict]) -> set[UUID]:
    if not values:
        return set()
    statement = insert(ReputationReview).values(values).on_conflict_do_nothing(
        constraint="uq_reputation_review_source",
    ).returning(ReputationReview.id)
    return set(await db.scalars(statement))


async def google_location(
    db: AsyncSession, workspace_id: UUID, location_id: str, *, lock: bool = False,
) -> ReputationGoogleLocation:
    query = select(ReputationGoogleLocation).where(
        ReputationGoogleLocation.workspace_id == workspace_id,
        ReputationGoogleLocation.location_id == location_id,
    )
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    row = await db.scalar(query)
    if row is None:
        raise HTTPException(404, "Local do Google não encontrado.")
    return row


def protect_credentials(credentials: dict[str, str]) -> str:
    try:
        key = base64.b64decode(settings.credential_encryption_key, validate=True)
    except ValueError:
        key = b""
    if len(key) != 32 or key == bytes(32):
        raise HTTPException(503, "Configure a chave de criptografia de credenciais do CRM.")
    return encrypt_payload(credentials)


class GoogleError(Exception):
    def __init__(self, code: str, *, ambiguous: bool = False):
        super().__init__(code)
        self.code = code
        self.ambiguous = ambiguous


@dataclass(frozen=True)
class GoogleTarget:
    account_id: str
    location_id: str

    @property
    def reviews_path(self) -> str:
        return f"accounts/{self.account_id}/locations/{self.location_id}/reviews"


@dataclass(frozen=True)
class GoogleReview:
    external_id: str
    author_name: str | None
    content: str | None
    rating: int | None
    reviewed_at: str | None
    reply: dict | None


def optional_string(value) -> str | None:
    return value if isinstance(value, str) else None


def parse_google_review(target: GoogleTarget, payload: dict) -> GoogleReview:
    review_id = payload.get("reviewId")
    if (
        not isinstance(review_id, str)
        or not REVIEW_ID.fullmatch(review_id)
        or payload.get("name") != f"{target.reviews_path}/{review_id}"
    ):
        raise GoogleError("google_unexpected_review")
    reviewer = payload.get("reviewer")
    name = None
    if isinstance(reviewer, dict) and reviewer.get("isAnonymous") is not True:
        name = optional_string(reviewer.get("displayName"))
    reply = payload.get("reviewReply")
    if "reviewReply" in payload and not isinstance(reply, dict):
        raise GoogleError("google_invalid_response")
    return GoogleReview(
        external_id=review_id, author_name=name, content=optional_string(payload.get("comment")),
        rating=STARS.get(optional_string(payload.get("starRating"))),
        reviewed_at=optional_string(payload.get("createTime")), reply=reply,
    )


class GoogleClient:
    """Transport only uses Google's documented hosts and never retries a write."""

    def __init__(self, http: httpx.AsyncClient, target: GoogleTarget):
        self.http = http
        self.target = target
        self.token = ""

    async def _request(self, method: str, url: str, *, write: bool = False, **kwargs) -> dict:
        try:
            # httpx timeouts are per phase. Bound the whole provider request as well.
            async with asyncio.timeout(10):
                response = await self.http.request(method, url, **kwargs)
        except (httpx.RequestError, TimeoutError):
            raise GoogleError("google_transport_error", ambiguous=write) from None
        if not response.is_success:
            definitive_rejection = response.status_code in {400, 401, 403, 404, 409, 412, 422}
            code = {
                401: "google_access_denied", 403: "google_access_denied",
                404: "google_not_found", 429: "google_rate_limited",
            }.get(response.status_code, "google_request_failed")
            raise GoogleError(code, ambiguous=write and not definitive_rejection)
        try:
            payload = response.json()
        except (ValueError, RecursionError):
            raise GoogleError("google_invalid_response", ambiguous=write) from None
        if not isinstance(payload, dict):
            raise GoogleError("google_invalid_response", ambiguous=write)
        return payload

    async def authenticate(self, credentials: dict[str, str]):
        payload = await self._request("POST", GOOGLE_TOKEN_URL, data={
            **credentials, "grant_type": "refresh_token",
        })
        token = payload.get("access_token")
        scope = payload.get("scope")
        if (
            not isinstance(token, str) or not re.fullmatch(r"[!-~]{1,4096}", token)
            or str(payload.get("token_type", "")).lower() != "bearer"
            or (scope is not None and (not isinstance(scope, str) or GOOGLE_SCOPE not in scope.split()))
        ):
            raise GoogleError("google_invalid_token")
        self.token = token

    async def _reviews(self, method: str, suffix: str = "", **kwargs) -> dict:
        return await self._request(
            method, f"{GOOGLE_API}/{self.target.reviews_path}{suffix}",
            headers={"Authorization": f"Bearer {self.token}"}, **kwargs,
        )

    async def list_page(self, *, page_size: int, page_token: str | None = None):
        params = {"pageSize": page_size}
        if page_token:
            params["pageToken"] = page_token
        payload = await self._reviews("GET", params=params)
        reviews = payload.get("reviews", [])
        next_token = payload.get("nextPageToken")
        if (
            not isinstance(reviews, list) or len(reviews) > page_size
            or any(not isinstance(item, dict) for item in reviews)
            or (next_token is not None and (not isinstance(next_token, str) or len(next_token) > 4096))
        ):
            raise GoogleError("google_invalid_response")
        return [parse_google_review(self.target, item) for item in reviews], next_token or None

    async def get(self, review_id: str) -> GoogleReview:
        if not REVIEW_ID.fullmatch(review_id):
            raise GoogleError("google_unexpected_review")
        remote = parse_google_review(self.target, await self._reviews("GET", f"/{review_id}"))
        if remote.external_id != review_id:
            raise GoogleError("google_unexpected_review")
        return remote

    async def submit(self, review_id: str, content: str) -> dict:
        # PUT is an upsert. Respect an existing reply and avoid resending a matching one.
        existing = (await self.get(review_id)).reply
        if existing is not None:
            if existing.get("comment") == content:
                return existing
            raise GoogleError("google_reply_exists")
        reply = await self._reviews("PUT", f"/{review_id}/reply", write=True, json={"comment": content})
        if reply.get("comment") != content or not optional_string(reply.get("updateTime")):
            raise GoogleError("google_unconfirmed_reply", ambiguous=True)
        return reply


def google_http_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=8.0, follow_redirects=False, trust_env=False)


@asynccontextmanager
async def authorized_google(target: GoogleTarget, credentials: dict[str, str]):
    async with google_http_client() as http:
        client = GoogleClient(http, target)
        await client.authenticate(credentials)
        yield client


def google_credentials(location: ReputationGoogleLocation) -> dict[str, str]:
    if location.encrypted_credentials is None:
        raise GoogleError("google_disconnected")
    try:
        data = decrypt_payload(location.encrypted_credentials)
        credentials = {key: data[key] for key in ("client_id", "client_secret", "refresh_token")}
        if not all(isinstance(value, str) and value for value in credentials.values()):
            raise ValueError
        return credentials
    except (InvalidTag, ValueError, KeyError, TypeError):
        raise GoogleError("google_credentials_unavailable") from None


async def fetch_google_review(review: ReputationReview, location: ReputationGoogleLocation) -> GoogleReview:
    target = GoogleTarget(location.account_id, location.location_id)
    async with authorized_google(target, google_credentials(location)) as google:
        return await google.get(review.external_id)


def observed_status(provider_reply: dict) -> str:
    return {"APPROVED": "published", "REJECTED": "provider_rejected"}.get(
        optional_string(provider_reply.get("reviewReplyState")), "submitted",
    )


def apply_observation(reply: ReputationReply, provider_reply: dict):
    reply.status = observed_status(provider_reply)
    reply.failure_code = "google_moderation_rejected" if reply.status == "provider_rejected" else None
    if reply.status == "published":
        reply.published_at = datetime.now(timezone.utc)

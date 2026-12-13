"""Workspace review inbox, manual import, and explicit public reply actions."""

from datetime import datetime, timezone
from hashlib import sha256
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response
from pydantic import (
    AwareDatetime, BaseModel, ConfigDict, Field, SecretStr, StrictBool, StringConstraints, ValidationError, field_validator, model_validator,
)
from python_multipart.exceptions import MultipartParseError
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser

from app.core.database import get_db
from app.core.dependencies import require_roles, require_workspace_member
from app.models.reputation import (
    ReputationGoogleLocation, ReputationModerationRequest, ReputationReclameAquiCompany, ReputationReply, ReputationReview,
)
from app.models.workspace import User
from app.services import reclame_aqui
from app.services import reputation as service


def private_response(response: Response):
    response.headers["Cache-Control"] = "no-store"


router = APIRouter(
    prefix="/workspaces/{workspace_id}/reputation", tags=["reputation"],
    dependencies=[Depends(private_response)],
)
DB = Annotated[AsyncSession, Depends(get_db)]
Member = Annotated[User, Depends(require_workspace_member)]
Reviewer = Annotated[User, Depends(require_roles("admin", "supervisor"))]
Admin = Annotated[User, Depends(require_roles("admin"))]
LocationId = Annotated[str, Path(pattern=r"^[0-9]{1,32}$")]
Provider = Literal["google_business", "reclame_aqui"]
Source = Literal["manual", "official_api"]
ReplyStatus = Literal[
    "draft", "approved", "publishing", "unknown", "failed", "submitted",
    "published", "provider_rejected", "published_manually",
]
REVIEWS = "/reviews"
DETAIL = REVIEWS + "/{review_id}"
REPLY = DETAIL + "/reply"
MODERATION = DETAIL + "/moderation"
MODERATION_PENDING = {"sending", "submitted", "uncertain"}
MAX_EVIDENCE_BODY = reclame_aqui.MAX_EVIDENCE_BYTES + 16_384
LOCATIONS = "/google/locations"
LOCATION = LOCATIONS + "/{location_id}"
RA_COMPANIES = "/reclame-aqui/companies"
RA_COMPANY = RA_COMPANIES + "/{company_id}"
CompanyId = Annotated[str, Path(pattern=r"^[1-9][0-9]{0,31}$")]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ExplicitConfirmation(Input):
    confirmed: Literal[True]

    @field_validator("confirmed", mode="before")
    @classmethod
    def require_true(cls, value):
        if value is not True:
            raise ValueError("A ação requer confirmação explícita.")
        return value


class ManualReview(Input):
    provider: Provider
    source_account: str = Field(default="manual", pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
    external_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:=~-]{0,511}$")
    source_url: str = Field(min_length=12, max_length=2048)
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=240)] | None = None
    author_name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=240)] | None = None
    content: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=16000)] | None = None
    rating: int | None = Field(default=None, strict=True, ge=0, le=10)
    reviewed_at: AwareDatetime | None = None

    @model_validator(mode="after")
    def check_source(self):
        if not service.source_link_allowed(self.provider, self.source_url):
            raise ValueError("Informe um link HTTPS do provedor da avaliação.")
        if self.provider == service.GOOGLE and self.rating is not None and not 1 <= self.rating <= 5:
            raise ValueError("Use uma nota de 1 a 5 para o Google Business Profile.")
        if any("\x00" in value for value in (self.title, self.author_name, self.content) if value is not None):
            raise ValueError("O texto não pode conter caracteres nulos.")
        return self


class GoogleConnection(ExplicitConfirmation):
    account_id: str = Field(pattern=r"^[0-9]{1,32}$")
    client_id: SecretStr
    client_secret: SecretStr
    refresh_token: SecretStr

    def credentials(self) -> dict[str, str]:
        data = {
            "client_id": self.client_id.get_secret_value(),
            "client_secret": self.client_secret.get_secret_value(),
            "refresh_token": self.refresh_token.get_secret_value(),
        }
        if not all(1 <= len(value) <= 4096 and value.isascii()
                   and all(33 <= ord(char) <= 126 for char in value) for value in data.values()):
            raise HTTPException(422, "Informe as credenciais OAuth do Google Business Profile.")
        return data


class GooglePage(Input):
    page_size: int = Field(default=50, ge=1, le=50, strict=True)
    page_token: str | None = Field(default=None, min_length=1, max_length=4096)


class HugMeConnection(ExplicitConfirmation):
    username: SecretStr
    password: SecretStr

    def credentials(self) -> dict[str, str]:
        username = self.username.get_secret_value()
        password = self.password.get_secret_value()
        if (":" in username or not all(
            1 <= len(value) <= 1024 and all(32 <= ord(char) <= 126 for char in value)
            for value in (username, password)
        )):
            raise HTTPException(422, "Informe as credenciais da API fornecidas pelo Reclame AQUI.")
        return {"username": username, "password": password}


class HugMePage(Input):
    page: int = Field(default=1, ge=1, le=10000, strict=True)
    page_size: int = Field(default=25, ge=1, le=50, strict=True)
    since: AwareDatetime | None = None


class Draft(Input):
    content: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4096)]
    revision: UUID | None = None

    @field_validator("content")
    @classmethod
    def check_text(cls, value: str) -> str:
        if "\x00" in value:
            raise ValueError("O texto não pode conter caracteres nulos.")
        return value


class Confirm(ExplicitConfirmation):
    revision: UUID


class ModerationSubmit(ExplicitConfirmation):
    request_id: UUID
    reason: int = Field(ge=1, le=9999, strict=True)
    message: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]
    migrate_to: str | None = Field(default=None, pattern=r"^[1-9][0-9]{0,31}$")

    @model_validator(mode="after")
    def validate_message(self):
        if "\x00" in self.message:
            raise ValueError("Informe uma justificativa sem caracteres nulos.")
        if self.migrate_to is not None and self.reason != 1:
            raise ValueError("Indique outra empresa somente para o motivo 1.")
        return self


class ModerationCheck(ExplicitConfirmation):
    request_id: UUID
    confirmed_absent: StrictBool = False


def moderation_out(row: ReputationModerationRequest | None) -> dict | None:
    if row is None:
        return None
    return {
        "request_id": row.request_id, "reason": row.reason, "status": row.status,
        "requested_at": row.requested_at, "failure_code": row.failure_code, "has_evidence": row.has_evidence,
    }


async def latest_moderation(db, review):
    return await db.scalar(select(ReputationModerationRequest).where(
        ReputationModerationRequest.workspace_id == review.workspace_id,
        ReputationModerationRequest.review_id == review.id,
    ).order_by(ReputationModerationRequest.requested_at.desc(), ReputationModerationRequest.request_id.desc())
        .limit(1).execution_options(populate_existing=True))


async def moderation_review(db, workspace_id, review_id, *, lock=False):
    review, _ = await service.get_review(db, workspace_id, review_id, lock=lock)
    if review.provider != service.RECLAME_AQUI or review.source != service.OFFICIAL:
        raise HTTPException(409, "Vincule a reclamação pela API oficial do Reclame AQUI.")
    return review


def reply_out(review: ReputationReview, reply: ReputationReply | None):
    if reply is None:
        return None
    return {
        "review_id": review.id,
        "revision": reply.revision,
        "content": reply.content,
        "status": reply.status,
        "publication_mode": "google_api" if (
            review.source == service.OFFICIAL and review.provider == service.GOOGLE
        ) else "manual",
        "author_id": reply.author_id,
        "approved_by": reply.approved_by,
        "approved_at": reply.approved_at,
        "publication_requested_by": reply.publication_requested_by,
        "publication_requested_at": reply.publication_requested_at,
        "published_at": reply.published_at,
        "failure_code": reply.failure_code,
    }


def complaint_out(complaint: reclame_aqui.Complaint):
    return {
        "public_id": complaint.public_id, "status": complaint.status_name, "status_id": complaint.status_id,
        "updated_at": complaint.updated_at, "interactions": complaint.interactions,
        "can_request_moderation": complaint.can_request_moderation, "moderation": complaint.moderation,
    }


def review_out(
    review: ReputationReview, reply: ReputationReply | None,
    live: service.GoogleReview | None = None, *, error: str | None = None,
    complaint: reclame_aqui.Complaint | None = None,
    moderation: ReputationModerationRequest | None = None,
):
    source_state = "manual"
    if review.source == service.OFFICIAL:
        source_state = "live" if live or complaint else "unavailable" if error else "live_required"
    current = live or complaint
    provider_reply = live.reply if live else None
    return {
        "id": review.id,
        "provider": review.provider,
        "source": review.source,
        "source_account": review.source_account,
        "external_id": review.external_id,
        "source_url": review.source_url,
        "provider_console_url": service.PROVIDER_CONSOLES[review.provider],
        "content_state": source_state,
        "provider_error": error,
        "title": complaint.title if complaint else review.title,
        "content": current.content if current else review.content,
        "author_name": current.author_name if current else review.author_name,
        "rating": current.rating if current else review.rating,
        "rating_scale": 5 if review.provider == service.GOOGLE else 10,
        "reviewed_at": current.reviewed_at if current else review.reviewed_at,
        **({"complaint": complaint_out(complaint)} if complaint else {}),
        "created_at": review.created_at,
        "provider_reply": {
            "content": service.optional_string(provider_reply.get("comment")),
            "moderation_state": service.optional_string(provider_reply.get("reviewReplyState")),
        } if provider_reply else None,
        "reply": reply_out(review, reply),
        "moderation_request": moderation_out(moderation),
    }


def location_out(location: ReputationGoogleLocation):
    return {
        "location_id": location.location_id, "account_id": location.account_id,
        "connected": location.encrypted_credentials is not None,
    }


def provider_error(error: service.GoogleError) -> HTTPException:
    status = 429 if error.code == "google_rate_limited" else 502
    return HTTPException(status, {"code": error.code, "message": "Não foi possível acessar o Google Business Profile."})


def checked_reply(reply: ReputationReply | None, revision: UUID | None) -> ReputationReply:
    if reply is None:
        raise HTTPException(404, "Resposta não encontrada.")
    if reply.revision != revision:
        raise HTTPException(409, "A resposta mudou. Recarregue a versão atual antes de continuar.")
    return reply


@router.get(REVIEWS)
async def inbox(
    workspace_id: UUID, db: DB, actor: Member,
    provider: Provider | None = None, source: Source | None = None,
    reply_status: ReplyStatus | Literal["none"] | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0, le=100000)] = 0,
):
    query = service.REVIEW_WITH_REPLY.where(ReputationReview.workspace_id == workspace_id)
    if provider:
        query = query.where(ReputationReview.provider == provider)
    if source:
        query = query.where(ReputationReview.source == source)
    if reply_status == "none":
        query = query.where(ReputationReply.review_id.is_(None))
    elif reply_status:
        query = query.where(ReputationReply.status == reply_status)
    rows = (await db.execute(query.order_by(
        ReputationReview.created_at.desc(), ReputationReview.id.desc(),
    ).offset(offset).limit(limit + 1))).all()
    return {
        "items": [review_out(*row) for row in rows[:limit]],
        "next_offset": offset + limit if len(rows) > limit else None,
    }


@router.post(REVIEWS + "/import", status_code=201)
async def import_review(workspace_id: UUID, body: ManualReview, response: Response, db: DB, actor: Member):
    inserted = await service.insert_reviews(db, [{
        **body.model_dump(), "workspace_id": workspace_id, "source": service.MANUAL, "imported_by": actor.id,
    }])
    review, reply = (await db.execute(service.REVIEW_WITH_REPLY.where(
        ReputationReview.workspace_id == workspace_id, ReputationReview.source == service.MANUAL,
        ReputationReview.provider == body.provider, ReputationReview.source_account == body.source_account,
        ReputationReview.external_id == body.external_id,
    ))).one()
    if inserted:
        service.audit(db, workspace_id, actor.id, "review_imported", review.id)
    else:
        response.status_code = 200
    return review_out(review, reply)


@router.get(DETAIL)
async def review_detail(workspace_id: UUID, review_id: UUID, db: DB, actor: Member):
    review, reply = await service.get_review(db, workspace_id, review_id)
    if review.source == service.MANUAL:
        return review_out(review, reply)
    if review.provider == service.RECLAME_AQUI:
        try:
            complaint = await reclame_aqui.fetch_complaint(db, review)
        except reclame_aqui.HugMeError as error:
            return review_out(review, reply, error=error.code, moderation=await latest_moderation(db, review))
        return review_out(review, reply, complaint=complaint, moderation=await latest_moderation(db, review))
    location = await service.google_location(db, workspace_id, review.source_account)
    try:
        live = await service.fetch_google_review(review, location)
    except service.GoogleError as error:
        return review_out(review, reply, error=error.code)
    return review_out(review, reply, live)


def same_moderation(row, digest):
    if row.fingerprint != digest:
        raise HTTPException(409, "Este pedido já foi usado com outros dados.")
    return moderation_out(row)


class ModerationBodyTooLarge(MultiPartException):
    pass


async def evidence_parts(request: Request):
    if request.headers.get("content-type", "").partition(";")[0].strip().lower() != "multipart/form-data":
        raise HTTPException(415, "Envie a evidência com o pedido em multipart/form-data.")

    async def bounded_stream():
        size = 0
        async for chunk in request.stream():
            size += len(chunk)
            if size > MAX_EVIDENCE_BODY:
                raise ModerationBodyTooLarge("A evidência deve ter até 1 MB.")
            yield chunk

    try:
        form = await MultiPartParser(request.headers, bounded_stream(), max_files=1, max_fields=1).parse()
    except ModerationBodyTooLarge as error:
        raise HTTPException(413, error.message) from None
    except (MultiPartException, MultipartParseError):
        raise HTTPException(422, "Envie o pedido confirmado e um único arquivo de evidência.") from None
    try:
        fields, upload = form.get("request"), form.get("file")
        if not isinstance(fields, str) or not isinstance(upload, UploadFile) or not upload.filename:
            raise HTTPException(422, "Envie o pedido confirmado e um único arquivo de evidência.")
        try:
            body = ModerationSubmit.model_validate_json(fields)
        except ValidationError:
            raise HTTPException(422, "Confira a justificativa, o motivo e a confirmação do pedido.") from None
        data = await upload.read(reclame_aqui.MAX_EVIDENCE_BYTES + 1)
        return body, reclame_aqui.moderation_evidence(upload.filename, data)
    finally:
        await form.close()


@router.post(MODERATION)
async def submit_moderation(workspace_id: UUID, review_id: UUID, body: ModerationSubmit, db: DB, actor: Reviewer):
    return await send_moderation(db, workspace_id, review_id, actor, body)


@router.post(MODERATION + "/with-evidence")
async def submit_moderation_with_evidence(
    workspace_id: UUID, review_id: UUID, request: Request, db: DB, actor: Reviewer,
):
    body, evidence = await evidence_parts(request)
    return await send_moderation(db, workspace_id, review_id, actor, body, evidence=evidence)


async def send_moderation(db, workspace_id, review_id, actor, body, *, evidence=None):
    review = await moderation_review(db, workspace_id, review_id)
    fingerprint = sha256(body.model_dump_json(exclude={"confirmed", "request_id"}).encode())
    if evidence is not None:
        fingerprint.update(b"\x00" + evidence.extension.encode("ascii") + b"\x00")
        fingerprint.update(evidence.content)
    digest = fingerprint.hexdigest()
    previous = await db.get(ReputationModerationRequest, (review_id, body.request_id))
    if previous is not None:
        return same_moderation(previous, digest)
    latest = await latest_moderation(db, review)
    if latest is not None and latest.status in MODERATION_PENDING:
        raise HTTPException(409, "Consulte o pedido existente antes de enviar outro.")
    previous_state = (latest.request_id, latest.status) if latest is not None else None
    company_id, ticket_id = review.source_account, review.external_id
    try:
        company = await reclame_aqui.company_record(db, workspace_id, company_id)
        if body.migrate_to == company_id:
            raise HTTPException(422, "A empresa de destino deve ser diferente da atual.")
        credentials = reclame_aqui.credentials(company)
        encrypted = company.encrypted_credentials
        async with reclame_aqui.authorized(credentials) as client:
            live = await client.get(company_id, ticket_id)
            review = await moderation_review(db, workspace_id, review_id, lock=True)
            previous = await db.get(ReputationModerationRequest, (review_id, body.request_id), populate_existing=True)
            if previous is not None:
                return same_moderation(previous, digest)
            latest = await latest_moderation(db, review)
            if ((latest.request_id, latest.status) if latest is not None else None) != previous_state:
                raise HTTPException(409, "A solicitação mudou. Atualize a reclamação.")
            if not live.can_request_moderation:
                raise HTTPException(409, "O Reclame AQUI não permite solicitar moderação neste momento.")
            company = await reclame_aqui.company_record(db, workspace_id, company_id, lock=True)
            if (company.encrypted_credentials != encrypted or review.source_account != company_id
                    or review.external_id != ticket_id):
                raise HTTPException(409, "A conexão mudou. Reabra a reclamação.")
            request = ReputationModerationRequest(
                workspace_id=workspace_id, review_id=review_id, request_id=body.request_id, actor_id=actor.id,
                reason=body.reason, status="sending", fingerprint=digest, requested_at=datetime.now(timezone.utc),
                source_requested_at=(live.moderation or {}).get("requested_at"),
                has_evidence=evidence is not None,
            )
            db.add(request)
            service.audit(db, workspace_id, actor.id, "moderation_requested", review_id, revision=body.request_id)
            await db.commit()
            try:
                await client.request_moderation(
                    ticket_id, reason=body.reason, message=body.message, migrate_to=body.migrate_to, evidence=evidence,
                )
            except reclame_aqui.HugMeError as error:
                status = "uncertain" if error.ambiguous else "rejected"
                failure_code = error.code
            else:
                status, failure_code = "submitted", None
    except reclame_aqui.HugMeError as error:
        raise hugme_error(error) from None
    await moderation_review(db, workspace_id, review_id, lock=True)
    row = await db.get(ReputationModerationRequest, (review_id, body.request_id), populate_existing=True)
    if row.status in {"sending", "uncertain"}:
        row.status, row.failure_code = status, failure_code
        service.audit(db, workspace_id, actor.id, f"moderation_{status}", review_id, revision=row.request_id)
    return moderation_out(row)


@router.get(MODERATION + "/companies")
async def moderation_companies(
    workspace_id: UUID, review_id: UUID, db: DB, actor: Reviewer,
    query: Annotated[str, Query(min_length=2, max_length=120)],
):
    review = await moderation_review(db, workspace_id, review_id)
    name = query.strip()
    if len(name) < 2 or not all(char.isprintable() for char in name):
        raise HTTPException(422, "Informe ao menos dois caracteres do nome da empresa.")
    try:
        company = await reclame_aqui.company_record(db, workspace_id, review.source_account)
        async with reclame_aqui.authorized(reclame_aqui.credentials(company)) as client:
            return await client.search_moderation_companies(company.company_id, name)
    except reclame_aqui.HugMeError as error:
        raise hugme_error(error) from None


@router.post(MODERATION + "/check")
async def check_moderation(workspace_id: UUID, review_id: UUID, body: ModerationCheck, db: DB, actor: Reviewer):
    review = await moderation_review(db, workspace_id, review_id)
    row = await latest_moderation(db, review)
    if row is None or row.request_id != body.request_id:
        raise HTTPException(409, "A solicitação mudou. Atualize a reclamação.")
    if row.status == "sending" and datetime.now(timezone.utc) - row.requested_at < service.PUBLISH_RECHECK_AFTER:
        return moderation_out(row)
    try:
        live = await reclame_aqui.fetch_complaint(db, review)
    except reclame_aqui.HugMeError as error:
        raise hugme_error(error) from None
    review = await moderation_review(db, workspace_id, review_id, lock=True)
    row = await latest_moderation(db, review)
    if row is None or row.request_id != body.request_id:
        raise HTTPException(409, "A solicitação mudou. Atualize a reclamação.")
    provider_state = {"provider": live.moderation, "can_request": live.can_request_moderation}
    if row.status not in MODERATION_PENDING:
        return {**moderation_out(row), **provider_state}
    observed = (live.moderation or {}).get("requested_at")
    if (observed is not None and (row.source_requested_at is None or observed > row.source_requested_at)
            and row.requested_at - service.PUBLISH_RECHECK_AFTER <= observed
            <= datetime.now(timezone.utc) + service.PUBLISH_RECHECK_AFTER):
        row.status, row.failure_code = "observed", None
    elif body.confirmed_absent:
        if not live.can_request_moderation or row.status != "uncertain":
            raise HTTPException(409, "O pedido ainda exige conferência no Reclame AQUI.")
        row.status, row.failure_code = "not_seen_confirmed", None
    elif row.status == "sending":
        row.status, row.failure_code = "uncertain", "hugme_moderation_not_observed"
    else:
        return {**moderation_out(row), **provider_state}
    service.audit(db, workspace_id, actor.id, f"moderation_{row.status}", review_id, revision=row.request_id)
    return {**moderation_out(row), **provider_state}


@router.post(REPLY + "/suggest")
async def suggest_reply(workspace_id: UUID, review_id: UUID, body: ExplicitConfirmation, db: DB, actor: Member):
    review, reply = await service.get_review(db, workspace_id, review_id)
    try:
        proposal = await service.suggest_reply(db, review, reply, actor)
    except service.GoogleError as error:
        raise provider_error(error) from None
    return {"text": proposal}


@router.get(LOCATIONS)
async def google_locations(workspace_id: UUID, db: DB, actor: Member):
    locations = await db.scalars(select(ReputationGoogleLocation).where(
        ReputationGoogleLocation.workspace_id == workspace_id,
    ).order_by(ReputationGoogleLocation.location_id))
    return [location_out(location) for location in locations]


@router.put(LOCATION)
async def connect_google(workspace_id: UUID, location_id: LocationId, body: GoogleConnection, db: DB, actor: Admin):
    credentials = body.credentials()
    encrypted = service.protect_credentials(credentials)
    try:
        async with service.authorized_google(service.GoogleTarget(body.account_id, location_id), credentials) as google:
            await google.list_page(page_size=1)
    except service.GoogleError as error:
        raise provider_error(error) from None

    statement = insert(ReputationGoogleLocation).values(
        location_id=location_id, workspace_id=workspace_id, account_id=body.account_id,
        encrypted_credentials=encrypted,
    ).on_conflict_do_update(
        index_elements=["location_id"], where=ReputationGoogleLocation.workspace_id == workspace_id,
        set_={"account_id": body.account_id, "encrypted_credentials": encrypted,
              "updated_at": datetime.now(timezone.utc)},
    ).returning(ReputationGoogleLocation)
    location = await db.scalar(statement)
    if location is None:
        raise HTTPException(409, "O local já possui um vínculo.")
    service.audit(db, workspace_id, actor.id, "google_connected", location_id=location_id)
    return location_out(location)


@router.delete(LOCATION, status_code=204)
async def disconnect_google(workspace_id: UUID, location_id: LocationId, db: DB, actor: Admin):
    location = await service.google_location(db, workspace_id, location_id, lock=True)
    if location.encrypted_credentials is not None:
        location.encrypted_credentials = None
        service.audit(db, workspace_id, actor.id, "google_disconnected", location_id=location_id)


@router.post(LOCATION + "/sync")
async def sync_google(workspace_id: UUID, location_id: LocationId, body: GooglePage, db: DB, actor: Reviewer):
    location = await service.google_location(db, workspace_id, location_id)
    encrypted = location.encrypted_credentials
    target = service.GoogleTarget(location.account_id, location_id)
    try:
        async with service.authorized_google(target, service.google_credentials(location)) as google:
            page, next_token = await google.list_page(page_size=body.page_size, page_token=body.page_token)
    except service.GoogleError as error:
        raise provider_error(error) from None
    current = await service.google_location(db, workspace_id, location_id, lock=True)
    if current.encrypted_credentials != encrypted:
        raise HTTPException(409, "O vínculo do Google mudou. Atualize a lista e tente novamente.")

    live_by_id = {item.external_id: item for item in page}
    await service.insert_reviews(db, [{
        "workspace_id": workspace_id, "provider": service.GOOGLE, "source": service.OFFICIAL,
        "source_account": location_id, "external_id": external_id,
    } for external_id in sorted(live_by_id)])
    rows = (await db.execute(service.REVIEW_WITH_REPLY.where(
        ReputationReview.workspace_id == workspace_id, ReputationReview.provider == service.GOOGLE,
        ReputationReview.source == service.OFFICIAL, ReputationReview.source_account == location_id,
        ReputationReview.external_id.in_(live_by_id),
    ))).all()
    by_id = {review.external_id: review_out(review, reply, live_by_id[review.external_id]) for review, reply in rows}
    return {"items": [by_id[external_id] for external_id in live_by_id], "next_page_token": next_token}


def hugme_error(error: reclame_aqui.HugMeError):
    descriptions = {
        "hugme_company_not_authorized": "A empresa não faz parte da organização autorizada no Reclame AQUI.",
        "hugme_rate_limited": "O Reclame AQUI limitou as consultas. Aguarde um minuto.",
        "hugme_access_denied": "O Reclame AQUI recusou o acesso. Confira as credenciais e a licença.",
        "hugme_disconnected": "Reconecte a empresa do Reclame AQUI para sincronizar.",
    }
    return HTTPException(error.status, {
        "code": error.code, "message": descriptions.get(error.code, "Não foi possível consultar o Reclame AQUI."),
    })


def hugme_company_out(row: ReputationReclameAquiCompany):
    return {"company_id": row.company_id, "name": row.name, "connected": row.encrypted_credentials is not None}


@router.get(RA_COMPANIES)
async def list_hugme_companies(workspace_id: UUID, db: DB, actor: Reviewer):
    rows = await db.scalars(select(ReputationReclameAquiCompany).where(
        ReputationReclameAquiCompany.workspace_id == workspace_id,
    ).order_by(ReputationReclameAquiCompany.company_id))
    return [hugme_company_out(row) for row in rows]


@router.put(RA_COMPANY)
async def connect_hugme(workspace_id: UUID, company_id: CompanyId, body: HugMeConnection, db: DB, actor: Admin):
    credentials = body.credentials()
    encrypted = service.protect_credentials(credentials)
    try:
        async with reclame_aqui.authorized(credentials) as client:
            name = await client.company_name(company_id)
    except reclame_aqui.HugMeError as error:
        raise hugme_error(error) from None
    company = ReputationReclameAquiCompany
    row = await db.scalar(insert(company).values(
        workspace_id=workspace_id, company_id=company_id, name=name, encrypted_credentials=encrypted,
    ).on_conflict_do_update(
        index_elements=[company.company_id], where=company.workspace_id == workspace_id,
        set_={"name": name, "encrypted_credentials": encrypted, "updated_at": datetime.now(timezone.utc)},
    ).returning(company))
    if row is None:
        raise HTTPException(409, "A empresa já possui um vínculo.")
    service.audit(db, workspace_id, actor.id, "hugme_connected", company_id=company_id)
    return hugme_company_out(row)


@router.delete(RA_COMPANY, status_code=204)
async def disconnect_hugme(workspace_id: UUID, company_id: CompanyId, db: DB, actor: Admin):
    try:
        row = await reclame_aqui.company_record(db, workspace_id, company_id, lock=True)
    except reclame_aqui.HugMeError as error:
        raise hugme_error(error) from None
    if row.encrypted_credentials is not None:
        row.encrypted_credentials = None
        service.audit(db, workspace_id, actor.id, "hugme_disconnected", company_id=company_id)


@router.post(RA_COMPANY + "/sync")
async def sync_hugme(workspace_id: UUID, company_id: CompanyId, body: HugMePage, db: DB, actor: Reviewer):
    try:
        company = await reclame_aqui.company_record(db, workspace_id, company_id)
        encrypted = company.encrypted_credentials
        async with reclame_aqui.authorized(reclame_aqui.credentials(company)) as client:
            live, next_page = await client.list_page(company_id, page=body.page, size=body.page_size, since=body.since)
        current = await reclame_aqui.company_record(db, workspace_id, company_id, lock=True)
    except reclame_aqui.HugMeError as error:
        raise hugme_error(error) from None
    if current.encrypted_credentials != encrypted:
        raise HTTPException(409, "O vínculo da empresa mudou. Atualize a lista e tente novamente.")
    await service.insert_reviews(db, [{
        "workspace_id": workspace_id, "provider": service.RECLAME_AQUI, "source": service.OFFICIAL,
        "source_account": company_id, "external_id": external_id,
    } for external_id in sorted(live)])
    rows = (await db.execute(service.REVIEW_WITH_REPLY.where(
        ReputationReview.workspace_id == workspace_id, ReputationReview.provider == service.RECLAME_AQUI,
        ReputationReview.source == service.OFFICIAL, ReputationReview.source_account == company_id,
        ReputationReview.external_id.in_(live),
    ))).all()
    by_id = {review.external_id: review_out(review, reply, complaint=live[review.external_id]) for review, reply in rows}
    return {"items": [by_id[external_id] for external_id in live], "next_page": next_page}


@router.put(REPLY)
async def save_draft(workspace_id: UUID, review_id: UUID, body: Draft, db: DB, actor: Member):
    review, reply = await service.get_review(db, workspace_id, review_id, lock=True)
    if review.provider == service.GOOGLE and len(body.content.encode("utf-8")) > service.GOOGLE_REPLY_LIMIT:
        raise HTTPException(422, "A resposta do Google deve ter até 4.096 bytes.")
    if reply is None:
        if body.revision is not None:
            raise HTTPException(409, "A versão informada não existe mais.")
        reply = ReputationReply(workspace_id=workspace_id, review_id=review_id, status="draft")
        db.add(reply)
    else:
        checked_reply(reply, body.revision)
        if reply.status not in service.DRAFT_EDITABLE_STATUSES:
            raise HTTPException(409, "A resposta já foi encaminhada para publicação.")
        if reply.status == "draft" and reply.content == body.content:
            return reply_out(review, reply)
    reply.content, reply.author_id, reply.revision = body.content, actor.id, uuid4()
    reply.status, reply.approved_by, reply.approved_at = "draft", None, None
    reply.publication_requested_by, reply.publication_requested_at, reply.failure_code = None, None, None
    service.audit(db, workspace_id, actor.id, "draft_saved", review_id, revision=reply.revision)
    await db.flush()
    return reply_out(review, reply)


@router.delete(REPLY, status_code=204)
async def discard_draft(workspace_id: UUID, review_id: UUID, revision: UUID, db: DB, actor: Member):
    _, reply = await service.get_review(db, workspace_id, review_id, lock=True)
    reply = checked_reply(reply, revision)
    if reply.status != "draft":
        raise HTTPException(409, "Somente um rascunho pode ser descartado.")
    await db.delete(reply)
    service.audit(db, workspace_id, actor.id, "draft_discarded", review_id, revision=revision)


@router.post(REPLY + "/approve")
async def approve_reply(workspace_id: UUID, review_id: UUID, body: Confirm, db: DB, actor: Reviewer):
    review, reply = await service.get_review(db, workspace_id, review_id, lock=True)
    reply = checked_reply(reply, body.revision)
    if reply.status == "approved":
        return reply_out(review, reply)
    if reply.status != "draft":
        raise HTTPException(409, "A resposta precisa estar em rascunho para aprovação.")
    reply.status, reply.approved_by, reply.approved_at = "approved", actor.id, datetime.now(timezone.utc)
    service.audit(db, workspace_id, actor.id, "reply_approved", review_id, revision=body.revision)
    return reply_out(review, reply)


@router.post(REPLY + "/confirm-external")
async def confirm_external(workspace_id: UUID, review_id: UUID, body: Confirm, db: DB, actor: Reviewer):
    review, reply = await service.get_review(db, workspace_id, review_id)
    reply = checked_reply(reply, body.revision)
    if review.source == service.OFFICIAL and review.provider == service.GOOGLE:
        raise HTTPException(409, "Use o fluxo de publicação do conector do Google.")
    if reply.status == "published_manually":
        return reply_out(review, reply)
    if reply.status != "approved":
        raise HTTPException(409, "Aprove a resposta antes de confirmar a publicação externa.")
    observed_at, provider_interaction_id = datetime.now(timezone.utc), None
    complaint = None
    source_identity = (review.source, review.provider, review.source_account, review.external_id)
    if review.source == service.OFFICIAL and review.provider == service.RECLAME_AQUI:
        if reply.approved_at is None:
            raise HTTPException(409, "A aprovação da resposta precisa de revisão.")
        try:
            complaint = await reclame_aqui.fetch_complaint(db, review)
        except reclame_aqui.HugMeError as error:
            raise hugme_error(error) from None
        earliest = reply.approved_at.replace(microsecond=0)
        observed_at = datetime.now(timezone.utc)
        matches = [
            item for item in complaint.interactions
            if item["type"] == "company" and item["text"] == reply.content
            and item["created_at"] is not None and earliest <= item["created_at"] <= observed_at
        ]
        if len(matches) != 1:
            raise HTTPException(409, "Não foi localizada uma resposta pública inequívoca com este texto após a aprovação.")
        observed_at, provider_interaction_id = matches[0]["created_at"], matches[0]["id"]

    review, reply = await service.get_review(db, workspace_id, review_id, lock=True)
    reply = checked_reply(reply, body.revision)
    if reply.status == "published_manually":
        return reply_out(review, reply)
    if reply.status != "approved" or (review.source, review.provider, review.source_account, review.external_id) != source_identity:
        raise HTTPException(409, "A resposta mudou. Abra a reclamação novamente.")
    reply.status, reply.published_at = "published_manually", observed_at
    service.audit(db, workspace_id, actor.id, "external_publication_confirmed", review_id,
                  revision=body.revision, provider_interaction_id=provider_interaction_id)
    result = reply_out(review, reply)
    if complaint is not None:
        result["verified_complaint"] = complaint_out(complaint)
    return result


@router.post(REPLY + "/publish")
async def publish_reply(workspace_id: UUID, review_id: UUID, body: Confirm, db: DB, actor: Reviewer):
    review, reply = await service.get_review(db, workspace_id, review_id, lock=True)
    reply = checked_reply(reply, body.revision)
    if review.source != service.OFFICIAL or review.provider != service.GOOGLE:
        raise HTTPException(409, "Publique no portal do provedor e confirme a publicação externa no CRM.")
    if reply.status == "draft":
        raise HTTPException(409, "Aprove a resposta antes de publicar.")
    if reply.status != "approved":
        return reply_out(review, reply)

    location = await service.google_location(db, workspace_id, review.source_account, lock=True)
    try:
        credentials = service.google_credentials(location)
    except service.GoogleError as error:
        raise provider_error(error) from None
    target = service.GoogleTarget(location.account_id, location.location_id)
    external_id, content, actor_id = review.external_id, reply.content, actor.id
    reply.status = "publishing"
    reply.publication_requested_by = actor_id
    reply.publication_requested_at = datetime.now(timezone.utc)
    service.audit(db, workspace_id, actor_id, "publication_requested", review_id, revision=body.revision)
    # Commit the claim before network I/O. A retry can read it, but cannot send again.
    await db.commit()
    provider_reply, failure = None, None
    try:
        async with service.authorized_google(target, credentials) as google:
            provider_reply = await google.submit(external_id, content)
    except service.GoogleError as error:
        failure = error
    review, reply = await service.get_review(db, workspace_id, review_id, lock=True)
    reply = checked_reply(reply, body.revision)
    if reply.status in {"publishing", "unknown"}:
        if failure:
            reply.status = "unknown" if failure.ambiguous else "failed"
            reply.failure_code = failure.code
        else:
            service.apply_observation(reply, provider_reply)
        service.audit(db, workspace_id, actor_id, f"publication_{reply.status}", review_id, revision=body.revision)
    return reply_out(review, reply)


@router.post(REPLY + "/reconcile")
async def reconcile_reply(workspace_id: UUID, review_id: UUID, body: Confirm, db: DB, actor: Reviewer):
    review, reply = await service.get_review(db, workspace_id, review_id)
    reply = checked_reply(reply, body.revision)
    if review.source != service.OFFICIAL or review.provider != service.GOOGLE:
        raise HTTPException(409, "A publicação externa deve ser confirmada manualmente.")
    if reply.status == "publishing" and (
        datetime.now(timezone.utc) - reply.publication_requested_at < service.PUBLISH_RECHECK_AFTER
    ):
        return reply_out(review, reply)
    if reply.status not in {"publishing", "unknown", "submitted"}:
        return reply_out(review, reply)
    observed_from_status = reply.status
    location = await service.google_location(db, workspace_id, review.source_account)
    target = service.GoogleTarget(location.account_id, location.location_id)
    try:
        async with service.authorized_google(target, service.google_credentials(location)) as google:
            remote = await google.get(review.external_id)
    except service.GoogleError as error:
        raise provider_error(error) from None
    review, reply = await service.get_review(db, workspace_id, review_id, lock=True)
    reply = checked_reply(reply, body.revision)
    if reply.status == observed_from_status:
        previous = (reply.status, reply.failure_code)
        if remote.reply and remote.reply.get("comment") == reply.content:
            service.apply_observation(reply, remote.reply)
        else:
            if reply.status == "publishing":
                reply.status = "unknown"
            reply.failure_code = "google_reply_mismatch" if remote.reply else "google_reply_not_observed"
        if previous != (reply.status, reply.failure_code):
            service.audit(db, workspace_id, actor.id, f"reconciled_{reply.status}", review_id, revision=body.revision)
    return reply_out(review, reply)

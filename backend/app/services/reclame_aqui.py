"""Access the contracted Reclame AQUI API through its official HugMe host."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from io import BytesIO
import re
from zipfile import BadZipFile, ZipFile

import httpx
from cryptography.exceptions import InvalidTag
from fastapi import HTTPException
from sqlalchemy import select

from app.core.encryption import decrypt_payload
from app.models.reputation import ReputationReclameAquiCompany
from app.services.reputation import optional_string


HOST = "https://app.hugme.com.br"
CLAIMS = "/api/ticket/v1/tickets"
COMPANIES = "/api/companies/v1/companies/organization"
ID = re.compile(r"[1-9][0-9]{0,31}")
PUBLIC_KINDS = {1: "consumer", 2: "company", 11: "evaluation"}
MODERATION = CLAIMS + "/moderation"
MAX_EVIDENCE_BYTES = 1_000_000
EVIDENCE_TYPES = {
    "pdf": "application/pdf", "png": "image/png", "jpeg": "image/jpeg", "jpg": "image/jpeg",
    "gif": "image/gif", "doc": "application/msword",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "xls": "application/vnd.ms-excel",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "csv": "text/csv", "mp3": "audio/mpeg", "wma": "audio/x-ms-wma", "ogg": "audio/ogg", "aac": "audio/aac",
}
MODERATION_SIGNATURES = {
    "pdf": (b"%PDF-",), "png": (b"\x89PNG\r\n\x1a\n",),
    "jpeg": (b"\xff\xd8\xff",), "gif": (b"GIF87a", b"GIF89a"),
    "doc": (bytes.fromhex("d0cf11e0a1b11ae1"),),
    "xls": (bytes.fromhex("d0cf11e0a1b11ae1"),),
    "mp3": (b"ID3", b"\xff\xfb", b"\xff\xf3", b"\xff\xf2"),
    "wma": (bytes.fromhex("3026b2758e66cf11a6d900aa0062ce6c"),),
    "ogg": (b"OggS",), "aac": (b"\xff\xf0", b"\xff\xf1", b"\xff\xf8", b"\xff\xf9"),
}
OOXML_MARKERS = {"docx": "word/document.xml", "xlsx": "xl/workbook.xml"}


@dataclass(frozen=True)
class ModerationEvidence:
    extension: str
    content: bytes

    @property
    def form_part(self):
        return f"evidencia-moderacao.{self.extension}", self.content, EVIDENCE_TYPES[self.extension]


def moderation_evidence(filename: str, data: bytes) -> ModerationEvidence:
    extension = filename.rpartition(".")[2].lower()
    if not data:
        raise HTTPException(422, "Selecione um arquivo com conteúdo.")
    if len(data) > MAX_EVIDENCE_BYTES:
        raise HTTPException(413, "A evidência deve ter até 1 MB.")
    extension = "jpeg" if extension == "jpg" else extension
    if extension not in EVIDENCE_TYPES:
        raise HTTPException(415, "Este formato de evidência não é aceito pelo Reclame AQUI.")
    if extension in OOXML_MARKERS:
        try:
            with ZipFile(BytesIO(data)) as package:
                names = set(package.namelist())
            valid = {OOXML_MARKERS[extension], "[Content_Types].xml"} <= names
        except BadZipFile:
            valid = False
    elif extension == "csv":
        # CSV has no magic number. Require text without embedded binary data.
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = data.decode("cp1252", errors="replace")
        valid = bool(text.strip()) and all(char.isprintable() or char in "\r\n\t" for char in text)
    else:
        valid = data.startswith(MODERATION_SIGNATURES[extension])
    if not valid:
        raise HTTPException(415, "O conteúdo do arquivo não corresponde ao formato selecionado.")
    return ModerationEvidence(extension, data)


class HugMeError(Exception):
    def __init__(self, code: str, *, status: int = 502, ambiguous: bool = False):
        super().__init__(code)
        self.code = code
        self.status = status
        self.ambiguous = ambiguous


@dataclass(frozen=True)
class Complaint:
    external_id: str
    public_id: str
    title: str | None
    content: str | None
    author_name: str | None
    rating: int | None
    reviewed_at: datetime | None
    updated_at: datetime | None
    status_id: int
    status_name: str | None
    interactions: list[dict]
    can_request_moderation: bool
    moderation: dict | None


def identifier(value) -> str | None:
    if type(value) is int:
        value = str(value)
    return value if isinstance(value, str) and ID.fullmatch(value) else None


def provider_datetime(value) -> datetime | None:
    if not isinstance(value, str) or len(value) > 40:
        return None
    try:
        timestamp = datetime.fromisoformat(value)
        return timestamp if timestamp.utcoffset() is not None else None
    except ValueError:
        return None


def _text(data, limit: int) -> str | None:
    text = optional_string(data)
    if text is None:
        return None
    return text.replace("\x00", "").strip()[:limit] or None


def _collection(payload, limit: int) -> list[dict]:
    if isinstance(payload, dict):
        payload = payload.get("data")
    if not isinstance(payload, list) or len(payload) > limit or any(not isinstance(item, dict) for item in payload):
        raise HugMeError("hugme_invalid_collection")
    return payload


def _public_interactions(raw) -> list[dict]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise HugMeError("hugme_invalid_ticket")
    items = []
    seen = set()
    for item in raw:
        if not isinstance(item, dict) or item.get("privacy") is not False:
            continue
        kind_id = item.get("ticket_interaction_type_id")
        if type(kind_id) is not int:
            continue
        kind = PUBLIC_KINDS.get(kind_id)
        key = item.get("ticket_interaction_id")
        if type(key) is int and key > 0:
            key = str(key)
        if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9_.:~-]{1,128}", key):
            continue
        message = _text(item.get("message"), 16000)
        if kind and key and key not in seen and message:
            seen.add(key)
            items.append({"id": key, "type": kind, "text": message,
                          "created_at": provider_datetime(item.get("creation_date"))})
    return items


def _moderation(raw) -> dict | None:
    if not isinstance(raw, dict):
        return None
    fields = {
        "status": _text(raw.get("status"), 120), "reason": _text(raw.get("reason"), 240),
        "requested_at": provider_datetime(raw.get("request_date")),
        "responded_at": provider_datetime(raw.get("response_date")),
    }
    return fields if any(value is not None for value in fields.values()) else None


def parse_ticket(company_id: str, payload: dict) -> Complaint | None:
    company, status = payload.get("company"), payload.get("ra_status")
    if not isinstance(company, dict) or identifier(company.get("id")) != company_id:
        raise HugMeError("hugme_unexpected_company")
    # The same account can carry unrelated channels in HugMe.
    if status is None:
        return None
    external_id = identifier(payload.get("id"))
    public_id = _text(payload.get("source_external_id"), 128)
    if not isinstance(status, dict) or type(status.get("id")) is not int or not external_id or not public_id:
        raise HugMeError("hugme_invalid_ticket")

    customer = payload.get("customer")
    name = _text(customer.get("name"), 240) if isinstance(customer, dict) else None
    rating = payload.get("rating")
    rating = int(rating) if isinstance(rating, str) and re.fullmatch(r"10|[0-9]", rating) else rating
    return Complaint(
        external_id=external_id, public_id=public_id, title=_text(payload.get("complaint_title"), 240),
        content=_text(payload.get("complaint_content"), 16000), author_name=name,
        rating=rating if type(rating) is int and 0 <= rating <= 10 else None,
        reviewed_at=provider_datetime(payload.get("creation_date")),
        updated_at=provider_datetime(payload.get("last_modification_date")),
        status_id=status["id"], status_name=_text(status.get("name"), 100),
        interactions=_public_interactions(payload.get("interactions")),
        can_request_moderation=payload.get("request_moderation") is True,
        moderation=_moderation(payload.get("moderation")),
    )


class HugMeClient:
    def __init__(self, http: httpx.AsyncClient):
        self.http = http
        self.token = ""

    async def _request(self, method: str, path: str, *, auth=None, params=None):
        headers = {"Accept": "application/json"}
        if auth is None:
            headers["Authorization"] = f"Bearer {self.token}"
        try:
            async with asyncio.timeout(12):
                response = await self.http.request(method, HOST + path, auth=auth, params=params, headers=headers)
        except (httpx.RequestError, TimeoutError):
            raise HugMeError("hugme_transport_error") from None
        if not response.is_success:
            code = {401: "hugme_access_denied", 403: "hugme_access_denied", 429: "hugme_rate_limited"}.get(
                response.status_code, "hugme_request_failed",
            )
            raise HugMeError(code, status=429 if response.status_code == 429 else 502)
        try:
            return response.json()
        except (ValueError, RecursionError):
            raise HugMeError("hugme_invalid_response") from None

    async def authenticate(self, username: str, password: str):
        data = await self._request("POST", "/api/auth/oauth/token", auth=(username, password),
                                   params={"grant_type": "client_credentials"})
        token = data.get("access_token") if isinstance(data, dict) else None
        if (not isinstance(token, str) or not re.fullmatch(r"[!-~]{1,4096}", token)
                or str(data.get("token_type", "")).lower() != "bearer"):
            raise HugMeError("hugme_invalid_token")
        self.token = token

    async def company_name(self, company_id: str) -> str | None:
        companies = _collection(await self._request("GET", COMPANIES), 1000)
        matches = [row for row in companies if identifier(row.get("companyId")) == company_id]
        if len(matches) != 1:
            raise HugMeError("hugme_company_not_authorized", status=422)
        return _text(matches[0].get("name"), 240)

    async def list_page(self, company_id: str, *, page: int, size: int, since: datetime | None = None):
        params = {"company.id[eq]": company_id, "page[size]": size, "page[number]": page,
                  "sort[last_modification_date]": "DESC"}
        if since is not None:
            params["last_modification_date[gte]"] = since.isoformat()
        raw = _collection(await self._request("GET", CLAIMS, params=params), size)
        tickets = {}
        for item in raw:
            if complaint := parse_ticket(company_id, item):
                tickets[complaint.external_id] = complaint
        return tickets, page + 1 if len(raw) == size else None

    async def get(self, company_id: str, ticket_id: str):
        if identifier(ticket_id) is None:
            raise HugMeError("hugme_invalid_ticket")
        rows = _collection(await self._request("GET", CLAIMS, params={
            "company.id[eq]": company_id, "id[eq]": ticket_id, "page[size]": 2,
        }), 2)
        if not rows:
            raise HugMeError("hugme_ticket_not_found", status=404)
        if len(rows) != 1 or identifier(rows[0].get("id")) != ticket_id:
            raise HugMeError("hugme_unexpected_ticket")
        complaint = parse_ticket(company_id, rows[0])
        if complaint is None:
            raise HugMeError("hugme_unexpected_ticket")
        return complaint


    async def search_moderation_companies(self, company_id: str, name: str):
        payload = await self._request("GET", MODERATION + "/companies", params={
            "companyName": name, "page": 1, "limit": 10,
        })
        matches = {}
        for row in _collection(payload, 10):
            identities = {key for field in ("companyId", "id") if (key := identifier(row.get(field))) is not None}
            if len(identities) != 1:
                continue
            number = identities.pop()
            label = _text(row.get("name") or row.get("companyName"), 240)
            if number != company_id and label and number not in matches:
                matches[number] = {"id": number, "name": label}
        return list(matches.values())


    async def request_moderation(
        self, ticket_id: str, *, reason: int, message: str, migrate_to: str | None,
        evidence: ModerationEvidence | None = None,
    ):
        if identifier(ticket_id) is None or (migrate_to is not None and identifier(migrate_to) is None):
            raise HugMeError("hugme_invalid_ticket")
        fields = {"id": ticket_id, "reason": str(reason), "message": message}
        if migrate_to is not None:
            fields["migrateTo"] = migrate_to
        parts = {key: (None, value) for key, value in fields.items()}
        if evidence is not None:
            parts["file"] = evidence.form_part
        try:
            async with asyncio.timeout(12):
                response = await self.http.post(
                    HOST + MODERATION,
                    headers={"Authorization": f"Bearer {self.token}", "Accept": "application/json"},
                    files=parts,
                )
        except (httpx.RequestError, TimeoutError):
            raise HugMeError("hugme_moderation_transport", ambiguous=True) from None
        if response.is_success:
            return
        if response.status_code in (400, 401, 403, 404, 409, 422, 429):
            code = {
                401: "hugme_access_denied", 403: "hugme_access_denied",
                429: "hugme_rate_limited", 409: "hugme_moderation_conflict",
            }.get(response.status_code, "hugme_moderation_rejected")
            raise HugMeError(code)
        raise HugMeError("hugme_moderation_response_unknown", ambiguous=True)


def http_client():
    return httpx.AsyncClient(timeout=8, follow_redirects=False, trust_env=False)


@asynccontextmanager
async def authorized(credentials: dict[str, str]):
    async with http_client() as http:
        client = HugMeClient(http)
        await client.authenticate(**credentials)
        yield client


def credentials(company: ReputationReclameAquiCompany) -> dict[str, str]:
    if not company.encrypted_credentials:
        raise HugMeError("hugme_disconnected")
    try:
        data = decrypt_payload(company.encrypted_credentials)
        values = {key: data[key] for key in ("username", "password")}
        if not all(isinstance(value, str) and value for value in values.values()):
            raise ValueError
        return values
    except (InvalidTag, ValueError, KeyError, TypeError):
        raise HugMeError("hugme_credentials_unavailable") from None


async def company_record(db, workspace_id, company_id, *, lock=False):
    stmt = select(ReputationReclameAquiCompany).where(
        ReputationReclameAquiCompany.company_id == company_id,
        ReputationReclameAquiCompany.workspace_id == workspace_id,
    )
    if lock:
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    row = await db.scalar(stmt)
    if row is None:
        raise HugMeError("hugme_company_not_found", status=404)
    return row


async def fetch_complaint(db, review):
    company = await company_record(db, review.workspace_id, review.source_account)
    async with authorized(credentials(company)) as client:
        return await client.get(company.company_id, review.external_id)

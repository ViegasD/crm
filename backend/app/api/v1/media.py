import asyncio
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, UploadFile
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import get_db
from app.core.dependencies import get_current_user, get_workspace_member, require_workspace_member
from app.core.minio import generate_presigned_url, upload_file
from app.models.conversation import Message
from app.models.workspace import User
from app.services.conversation_service import get_visible_conversation_or_404
from app.services.privacy_attachments import is_withdrawn

router = APIRouter(prefix="/media", tags=["media"])

ALLOWED_MIME_TYPES = {
    "image/jpeg", "image/png", "image/gif", "image/webp",
    "audio/mpeg", "audio/ogg", "audio/wav", "audio/mp4",
    "video/mp4", "video/webm",
    "application/pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
}

BUCKET = settings.minio_bucket
MAX_UPLOAD_BYTES = 25 * 1024 * 1024


def _validate_upload(file: UploadFile, content: bytes) -> None:
    if file.content_type not in ALLOWED_MIME_TYPES:
        raise HTTPException(status_code=415, detail="Unsupported media type")

    if not file.filename:
        raise HTTPException(status_code=400, detail="Filename is required")

    if len(content) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="File too large (max 25 MB)")


@router.post("/upload")
async def upload_media(
    file: UploadFile,
    workspace_id: uuid.UUID,
    current_user: Annotated[User, Depends(require_workspace_member)],
):
    content = await file.read(MAX_UPLOAD_BYTES + 1)
    _validate_upload(file, content)

    filename = file.filename.replace("\\", "/").rsplit("/", 1)[-1]
    if filename in {"", ".", ".."} or len(filename.encode("utf-8")) > 255 or any(ord(c) < 32 for c in filename):
        raise HTTPException(422, "Nome de arquivo inválido.")
    key = f"{workspace_id}/uploads/{uuid.uuid4()}/{filename}"
    await asyncio.to_thread(upload_file, BUCKET, key, content, file.content_type)

    presigned = generate_presigned_url(BUCKET, key)
    return {"key": key, "url": presigned}


@router.get("/presign")
async def presign(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    key: str = Query(..., max_length=1024),
):
    try:
        path = key.split("/")
        workspace = path[0]
        workspace_id = uuid.UUID(workspace)
        if workspace != str(workspace_id) or len(path) not in (3, 4) or any(p in {"", ".", ".."} for p in path):
            raise ValueError
    except ValueError:
        raise HTTPException(404, "Arquivo não encontrado.") from None
    await get_workspace_member(workspace_id, current_user, db)
    if await is_withdrawn(db, workspace_id, key):
        raise HTTPException(404, "Arquivo não encontrado.")
    if len(path) == 3:
        message = await db.scalar(select(Message).where(
            Message.workspace_id == workspace_id, Message.attachments.contains([{"key": key}]),
        ).limit(1))
        if message is None:
            raise HTTPException(404, "Arquivo não encontrado.")
        await get_visible_conversation_or_404(db, workspace_id, message.conversation_id, current_user.id)
    elif path[1] != "uploads":
        raise HTTPException(404, "Arquivo não encontrado.")
    url = generate_presigned_url(BUCKET, key)
    return {"url": url}

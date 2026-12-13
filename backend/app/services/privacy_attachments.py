"""Track confirmed attachment removals and make retries safe."""

import asyncio
import logging
from collections import defaultdict
from contextlib import closing
from datetime import datetime, timedelta, timezone
from hashlib import sha256

from botocore.exceptions import BotoCoreError, ClientError
from cryptography.exceptions import InvalidTag
from fastapi import HTTPException
from sqlalchemy import or_, select, text, union_all

from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.core.encryption import decrypt_payload, encrypt_payload
from app.core.minio import get_minio_privacy_client
from app.models.audit import SecurityAuditLog
from app.models.conversation import CannedResponse, Message
from app.models.privacy import PrivacyAttachmentPurge as Purge, PrivacyRequest, PrivacyRestoreFileBlock
from app.services.privacy_export import MAX_EXPORT_FILES, MISSING_OBJECT_CODES, storage_key


logger = logging.getLogger(__name__)
VERSION_BATCH = 50
RETRY_MAX_SECONDS = 3600


def key_fingerprint(key):
    return sha256(key.encode("utf-8")).hexdigest()


def _target():
    identity = (settings.minio_endpoint, str(settings.minio_use_ssl), settings.minio_bucket)
    return key_fingerprint("|".join(identity))


def attachment_keys(items):
    return [item.get("key") for item in items if isinstance(item, dict)]


async def lock_keys(db, workspace_id, keys, *, require_available=True):
    hashes = sorted({key_fingerprint(key) for key in keys
                     if isinstance(key, str) and key.startswith(str(workspace_id) + "/")})
    if not hashes:
        return
    for fingerprint in hashes:
        await db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:privacy_key, 0))"),
                         {"privacy_key": f"privacy:{workspace_id}:{fingerprint}"})
    if require_available and await _withdrawn(db, workspace_id, hashes):
        raise HTTPException(409, "Um dos arquivos foi retirado por uma solicitação de privacidade.")


async def _withdrawn(db, workspace_id, fingerprints):
    matches = union_all(
        select(Purge.fingerprint).where(Purge.workspace_id == workspace_id, Purge.fingerprint.in_(fingerprints)),
        select(PrivacyRestoreFileBlock.fingerprint).where(
            PrivacyRestoreFileBlock.workspace_id == workspace_id, PrivacyRestoreFileBlock.fingerprint.in_(fingerprints),
        ),
    ).limit(1)
    return await db.scalar(matches) is not None


async def is_withdrawn(db, workspace_id, key):
    return await _withdrawn(db, workspace_id, [key_fingerprint(key)])


async def _has_other_reference(db, keys, *, ignore_messages=()):
    match = or_(*(Message.attachments.contains([{"key": key}]) for key in keys))
    found = await db.scalar(select(Message.id).where(match, Message.id.not_in(ignore_messages)).limit(1))
    if found is not None:
        return True
    templates = or_(*(CannedResponse.attachments.contains([{"key": key}]) for key in keys))
    return await db.scalar(select(CannedResponse.id).where(templates).limit(1)) is not None


async def schedule(db, request, rows, now):
    keys = set()
    for message in rows:
        for attachment in message.attachments:
            key = storage_key(message, attachment)
            if key is None:
                raise HTTPException(409, "Há anexos externos, pendentes ou sem vínculo seguro. Revise esses arquivos.")
            keys.add(key)
    if not keys:
        return 0
    if len(keys) > MAX_EXPORT_FILES:
        raise HTTPException(413, "A quantidade de anexos excede o limite desta solicitação.")
    await lock_keys(db, request.workspace_id, keys)
    if await _has_other_reference(db, sorted(keys), ignore_messages=[message.id for message in rows]):
        raise HTTPException(409, "Há anexos usados em outro atendimento ou resposta rápida. Revise esses vínculos.")
    try:
        target = _target()
        jobs = [Purge(
            workspace_id=request.workspace_id, request_id=request.id, fingerprint=key_fingerprint(key),
            encrypted_locator=encrypt_payload({"key": key, "target": target}), available_at=now,
        ) for key in sorted(keys)]
    except (TypeError, ValueError):
        raise HTTPException(503, "Configure a chave de criptografia para remover anexos.") from None
    db.add_all(jobs)
    return len(jobs)


async def summaries(db, workspace_id, request_ids):
    if not request_ids:
        return {}
    rows = await db.execute(select(Purge.request_id, Purge.removed_at, Purge.issue).where(
        Purge.workspace_id == workspace_id, Purge.request_id.in_(request_ids),
    ))
    results = defaultdict(lambda: {"total": 0, "removed": 0, "issues": set()})
    for request_id, removed_at, issue in rows:
        result = results[request_id]
        result["total"] += 1
        result["removed"] += int(removed_at is not None)
        if issue:
            result["issues"].add(issue)
    for result in results.values():
        result["issues"] = sorted(result["issues"])
    return dict(results)


class PurgeBlocked(Exception):
    def __init__(self, issue):
        self.issue = issue


def _missing(client, bucket, key):
    try:
        client.head_object(Bucket=bucket, Key=key)
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") in MISSING_OBJECT_CODES:
            return True
        raise
    return False


def _remove_batch(client, bucket, key):
    status = client.get_bucket_versioning(Bucket=bucket).get("Status")
    if status is None:
        client.delete_object(Bucket=bucket, Key=key)
        return _missing(client, bucket, key)
    if status not in {"Enabled", "Suspended"}:
        raise PurgeBlocked("unknown_versioning")

    if not _missing(client, bucket, key):
        # Keep a current delete marker while historical data versions are removed.
        client.delete_object(Bucket=bucket, Key=key)
    found = client.list_object_versions(Bucket=bucket, Prefix=key, MaxKeys=VERSION_BATCH)
    # Version rows and markers for longer names sharing the prefix are always out of scope.
    versions = [entry for entry in found.get("Versions", []) if entry["Key"] == key]
    markers = [entry for entry in found.get("DeleteMarkers", []) if entry["Key"] == key]
    previous_markers = [entry for entry in markers if entry["IsLatest"] is False]
    candidates = versions or previous_markers
    if not candidates:
        if found.get("IsTruncated") and found.get("NextKeyMarker") in {None, key}:
            raise PurgeBlocked("unknown_versioning")
        candidates = markers
    if not candidates:
        return _missing(client, bucket, key)
    objects = [{"Key": key, "VersionId": item["VersionId"]} for item in candidates]
    if any(not isinstance(item["VersionId"], str) or not item["VersionId"] for item in objects):
        raise PurgeBlocked("unknown_versioning")
    response = client.delete_objects(Bucket=bucket, Delete={"Objects": objects, "Quiet": True})
    if any(item.get("Code") not in {"NoSuchKey", "NoSuchVersion"} for item in response.get("Errors", [])):
        raise PurgeBlocked("storage_denied")
    # Re-list before marking complete, including after an interrupted batch.
    return False


def _remove_from_storage(key):
    with closing(get_minio_privacy_client()) as client:
        return _remove_batch(client, settings.minio_bucket, key)


def _key_for_job(job):
    try:
        locator = decrypt_payload(job.encrypted_locator)
        key = locator["key"]
        if not isinstance(key, str) or not key.startswith(str(job.workspace_id) + "/"):
            raise ValueError
        if key_fingerprint(key) != job.fingerprint:
            raise ValueError
    except (InvalidTag, KeyError, TypeError, ValueError):
        raise PurgeBlocked("locator_invalid") from None
    if locator.get("target") != _target():
        raise PurgeBlocked("storage_changed")
    return key


def _retry(job, now, issue):
    job.attempts += 1
    job.issue = issue
    job.available_at = now + timedelta(seconds=min(RETRY_MAX_SECONDS, 15 * 2 ** min(job.attempts, 8)))


async def process_next(db, now):
    due = select(Purge.request_id).where(Purge.removed_at.is_(None), Purge.available_at <= now)
    request = await db.scalar(select(PrivacyRequest).where(
        PrivacyRequest.status == "erasing", PrivacyRequest.id.in_(due),
    ).order_by(PrivacyRequest.updated_at, PrivacyRequest.id).limit(1).with_for_update(skip_locked=True))
    if request is None:
        return False
    job = await db.scalar(select(Purge).where(
        Purge.request_id == request.id, Purge.removed_at.is_(None), Purge.available_at <= now,
    ).order_by(Purge.available_at, Purge.fingerprint).limit(1).with_for_update())
    if job is None:
        return False
    try:
        if job.workspace_id != request.workspace_id:
            raise PurgeBlocked("locator_invalid")
        key = _key_for_job(job)
        await lock_keys(db, request.workspace_id, [key], require_available=False)
        if await _has_other_reference(db, [key]):
            raise PurgeBlocked("shared_reference")
        removed = await asyncio.to_thread(_remove_from_storage, key)
    except PurgeBlocked as error:
        _retry(job, now, error.issue)
        return True
    except ClientError as error:
        code = error.response.get("Error", {}).get("Code")
        _retry(job, now, "storage_denied" if code in {"403", "AccessDenied", "InvalidAccessKeyId"} else "storage_unavailable")
        return True
    except (BotoCoreError, KeyError, TypeError, ValueError, OSError):
        _retry(job, now, "storage_unavailable")
        return True
    job.attempts = 0
    job.issue = None
    if not removed:
        job.available_at = now + timedelta(seconds=2)
        return True
    job.encrypted_locator, job.removed_at = None, now
    await db.flush()
    if await db.scalar(select(Purge.fingerprint).where(
        Purge.request_id == request.id, Purge.removed_at.is_(None),
    ).limit(1)) is None:
        request.status, request.closed_at = "completed", now
        db.add(SecurityAuditLog(
            workspace_id=request.workspace_id, action="privacy.attachments_removed",
            target_type="privacy_request", target_id=request.id,
        ))
    return True


async def run_purges():
    while True:
        try:
            for _ in range(4):
                async with AsyncSessionLocal.begin() as db:
                    if not await process_next(db, datetime.now(timezone.utc)):
                        break
        except Exception as error:
            logger.warning("Privacy attachment worker failed: %s", type(error).__name__)
        await asyncio.sleep(5)

"""Account-scoped authenticator enrollment, verification and token issuance."""

import base64
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import re
import secrets
from urllib.parse import quote, urlencode
from uuid import UUID, uuid4

from cryptography.exceptions import InvalidTag
from fastapi import HTTPException
from jose import JWTError, jwt
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from app.core.config import settings
from app.core.encryption import decrypt_payload, encrypt_payload
from app.core.security import ALGORITHM, create_access_token, create_refresh_token, decode_token, verify_password
from app.models.two_factor import UserTwoFactor
from app.models.workspace import User
from app.schemas.auth import TokenResponse
from app.schemas.two_factor import LoginChallenge, RecoveryCodes, TwoFactorSetup

SETUP_SECONDS = 600
CHALLENGE_SECONDS = 300
CHALLENGE_ATTEMPTS = 5
ACCOUNT_ATTEMPTS = 10
ACCOUNT_WINDOW_SECONDS = 900
TOTP_PERIOD = 30
CHALLENGE_FORMAT = re.compile(r"[A-Za-z0-9_-]{43}")
RECOVERY_FORMAT = re.compile(r"[0-9A-F]{20}")


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


async def lock_account(db: AsyncSession, user_id: UUID) -> tuple[User, UserTwoFactor | None]:
    # The user row serializes all factor changes, including first enrollment.
    user = await db.get(User, user_id, with_for_update=True, populate_existing=True)
    if user is None:
        raise HTTPException(401, "Invalid credentials")
    state = await db.get(UserTwoFactor, user_id)
    return user, state


async def password_matches(password: str, user: User) -> bool:
    return await run_in_threadpool(verify_password, password, user.password_hash)


def require_encryption_key() -> None:
    try:
        key = base64.b64decode(settings.credential_encryption_key, validate=True)
    except ValueError:
        key = b""
    if len(key) != 32 or key == bytes(32):
        raise HTTPException(503, "Authenticator protection is unavailable")


def read_secret(state: UserTwoFactor) -> str:
    require_encryption_key()
    try:
        payload = decrypt_payload(state.encrypted_secret or "")
        secret = payload["totp"]
        if payload["user_id"] != str(state.user_id) or len(base64.b32decode(secret)) != 20:
            raise ValueError
        return secret
    except (InvalidTag, ValueError, KeyError, TypeError):
        raise HTTPException(503, "Authenticator protection is unavailable") from None


def expected_totp(secret: str, step: int) -> str:
    digest = hmac.digest(base64.b32decode(secret), step.to_bytes(8, "big"), hashlib.sha1)
    offset = digest[-1] & 15
    value = int.from_bytes(digest[offset:offset + 4], "big") & 0x7FFFFFFF
    return f"{value % 1000000:06d}"


def consume_totp(state: UserTwoFactor, code: str, now: datetime) -> bool:
    if not re.fullmatch(r"[0-9]{6}", code):
        return False
    secret = read_secret(state)
    current = int(now.timestamp()) // TOTP_PERIOD
    last = state.last_totp_step if state.last_totp_step is not None else -1
    for step in (current, current - 1, current + 1):
        if step > last and hmac.compare_digest(expected_totp(secret, step), code):
            state.last_totp_step = step
            return True
    return False


def recovery_digest(user_id: UUID, normalized_code: str) -> str:
    return hashlib.sha256(f"crm-recovery:{user_id}:{normalized_code}".encode()).hexdigest()


def consume_factor(state: UserTwoFactor, code: str, now: datetime) -> bool:
    code = code.strip()
    if consume_totp(state, code, now):
        return True
    if len(code) > 32 or not code.isascii():
        return False
    normalized = code.upper().replace("-", "").replace(" ", "")
    if not RECOVERY_FORMAT.fullmatch(normalized):
        return False
    digest = recovery_digest(state.user_id, normalized)
    for index, saved in enumerate(state.recovery_hashes):
        if hmac.compare_digest(saved, digest):
            state.recovery_hashes = state.recovery_hashes[:index] + state.recovery_hashes[index + 1:]
            return True
    return False


def replace_recovery_codes(state: UserTwoFactor) -> RecoveryCodes:
    values = [secrets.token_hex(10).upper() for _ in range(8)]
    state.recovery_hashes = [recovery_digest(state.user_id, code) for code in values]
    return RecoveryCodes(recovery_codes=[
        "-".join(code[start:start + 4] for start in range(0, len(code), 4))
        for code in values
    ])


def clear_challenge(state: UserTwoFactor) -> None:
    state.challenge_digest = None
    state.challenge_expires_at = None
    state.challenge_failures = 0


def clear_failures(state: UserTwoFactor) -> None:
    state.failed_attempts = 0
    state.attempt_window_end = None


def retry_later(seconds: int) -> HTTPException:
    return HTTPException(429, "Too many verification attempts", headers={"Retry-After": str(max(1, seconds))})


def check_attempt_budget(state: UserTwoFactor, now: datetime) -> None:
    if state.attempt_window_end and now >= state.attempt_window_end:
        clear_failures(state)
    if state.failed_attempts >= ACCOUNT_ATTEMPTS and state.attempt_window_end:
        raise retry_later(int((state.attempt_window_end - now).total_seconds()))


async def reject_code(db: AsyncSession, state: UserTwoFactor, now: datetime, *, challenge: bool = False) -> None:
    if state.attempt_window_end is None:
        state.attempt_window_end = now + timedelta(seconds=ACCOUNT_WINDOW_SECONDS)
    state.failed_attempts += 1
    challenge_exhausted = False
    if challenge:
        state.challenge_failures += 1
        challenge_exhausted = state.challenge_failures >= CHALLENGE_ATTEMPTS
        if challenge_exhausted or state.failed_attempts >= ACCOUNT_ATTEMPTS:
            clear_challenge(state)
    # Auth errors roll back the normal request transaction. Persist the retry budget first.
    limited = state.failed_attempts >= ACCOUNT_ATTEMPTS
    retry_after = int((state.attempt_window_end - now).total_seconds())
    await db.commit()
    if limited or challenge_exhausted:
        raise retry_later(retry_after if limited else 1)
    raise HTTPException(401, "Invalid verification code")


def issue_tokens(user_id: UUID, state: UserTwoFactor | None) -> TokenResponse:
    subject = str(user_id)
    if not state or state.refresh_generation is None:
        return TokenResponse(access_token=create_access_token(subject), refresh_token=create_refresh_token(subject))
    generation = str(state.refresh_generation)
    expiry = utc_now() + timedelta(days=settings.refresh_token_expire_days)
    return TokenResponse(
        access_token=create_access_token(subject, {"auth_generation": generation}),
        refresh_token=jwt.encode(
            {"sub": subject, "exp": expiry, "type": "refresh", "auth_generation": generation},
            settings.secret_key,
            algorithm=ALGORITHM,
        ),
    )


async def password_login(db: AsyncSession, email: str, password: str) -> TokenResponse | LoginChallenge:
    user = await db.scalar(select(User).where(User.email == email))
    if user is None or not await password_matches(password, user):
        raise HTTPException(401, "Invalid credentials")
    checked_hash = user.password_hash
    user, state = await lock_account(db, user.id)
    if user.password_hash != checked_hash:
        raise HTTPException(401, "Invalid credentials")
    if state is None or not state.enabled:
        return issue_tokens(user.id, state)
    now = utc_now()
    check_attempt_budget(state, now)
    token = secrets.token_urlsafe(32)
    state.challenge_digest = hashlib.sha256(token.encode()).hexdigest()
    state.challenge_expires_at = now + timedelta(seconds=CHALLENGE_SECONDS)
    state.challenge_failures = 0
    await db.commit()
    return LoginChallenge(challenge_token=token, expires_in=CHALLENGE_SECONDS)


async def refresh_session(db: AsyncSession, token: str) -> TokenResponse:
    invalid = HTTPException(401, "Invalid refresh token")
    try:
        payload = decode_token(token)
        if payload.get("type") != "refresh":
            raise invalid
        subject = UUID(payload["sub"])
    except (JWTError, KeyError, TypeError, ValueError):
        raise invalid from None
    user, state = await lock_account(db, subject)
    generation = str(state.refresh_generation) if state and state.refresh_generation is not None else None
    if payload.get("auth_generation") != generation or (state and state.enabled and generation is None):
        raise invalid
    return issue_tokens(user.id, state)


async def complete_challenge(db: AsyncSession, token: str, code: str) -> TokenResponse:
    invalid = HTTPException(410, "Login challenge expired or already used")
    if not CHALLENGE_FORMAT.fullmatch(token):
        raise invalid
    digest = hashlib.sha256(token.encode()).hexdigest()
    user_id = await db.scalar(select(UserTwoFactor.user_id).where(UserTwoFactor.challenge_digest == digest))
    if user_id is None:
        raise invalid
    user, state = await lock_account(db, user_id)
    now = utc_now()
    if (
        state is None or not state.enabled or state.challenge_digest != digest
        or state.challenge_expires_at is None or state.challenge_expires_at <= now
    ):
        raise invalid
    check_attempt_budget(state, now)
    if not consume_factor(state, code, now):
        await reject_code(db, state, now, challenge=True)
    clear_challenge(state)
    clear_failures(state)
    response = issue_tokens(user.id, state)
    await db.commit()
    return response


async def begin_setup(db: AsyncSession, user_id: UUID, password: str) -> TwoFactorSetup:
    user, state = await lock_account(db, user_id)
    if not await password_matches(password, user):
        raise HTTPException(401, "Invalid credentials")
    if state and state.enabled:
        raise HTTPException(409, "Authenticator is already enabled")
    require_encryption_key()
    now = utc_now()
    if state is None:
        state = UserTwoFactor(user_id=user.id)
        db.add(state)
    else:
        check_attempt_budget(state, now)
    secret = base64.b32encode(secrets.token_bytes(20)).decode()
    state.encrypted_secret = encrypt_payload({"user_id": str(user.id), "totp": secret})
    state.setup_expires_at = now + timedelta(seconds=SETUP_SECONDS)
    state.last_totp_step = None
    issuer = "CRM"
    query = urlencode({"secret": secret, "issuer": issuer, "algorithm": "SHA1", "digits": 6, "period": TOTP_PERIOD})
    label = f"{quote(issuer, safe='')}:{quote(user.email, safe='')}"
    await db.commit()
    return TwoFactorSetup(secret=secret, otpauth_uri=f"otpauth://totp/{label}?{query}", expires_in=SETUP_SECONDS)


async def enable(db: AsyncSession, user_id: UUID, code: str) -> RecoveryCodes:
    _, state = await lock_account(db, user_id)
    now = utc_now()
    if state and state.enabled:
        raise HTTPException(409, "Authenticator is already enabled")
    if state is None or state.setup_expires_at is None or state.setup_expires_at <= now:
        raise HTTPException(410, "Authenticator setup expired")
    check_attempt_budget(state, now)
    if not consume_totp(state, code.strip(), now):
        await reject_code(db, state, now)
    state.enabled = True
    state.setup_expires_at = None
    state.refresh_generation = uuid4()
    clear_failures(state)
    result = replace_recovery_codes(state)
    await db.commit()
    return result


async def confirm_account_factor(
    db: AsyncSession, user_id: UUID, password: str, code: str,
) -> UserTwoFactor:
    user, state = await lock_account(db, user_id)
    if not await password_matches(password, user):
        raise HTTPException(401, "Invalid credentials")
    if state is None or not state.enabled:
        raise HTTPException(409, "Authenticator is disabled")
    now = utc_now()
    check_attempt_budget(state, now)
    if not consume_factor(state, code, now):
        await reject_code(db, state, now)
    clear_failures(state)
    clear_challenge(state)
    return state


async def regenerate(db: AsyncSession, user_id: UUID, password: str, code: str) -> RecoveryCodes:
    state = await confirm_account_factor(db, user_id, password, code)
    result = replace_recovery_codes(state)
    await db.commit()
    return result


async def disable(db: AsyncSession, user_id: UUID, password: str, code: str) -> None:
    state = await confirm_account_factor(db, user_id, password, code)
    state.enabled = False
    state.encrypted_secret = None
    state.setup_expires_at = None
    state.last_totp_step = None
    state.recovery_hashes = []
    state.refresh_generation = uuid4()
    await db.commit()

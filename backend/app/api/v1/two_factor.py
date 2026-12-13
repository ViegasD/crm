from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.dependencies import get_current_user
from app.models.two_factor import UserTwoFactor
from app.models.workspace import User
from app.schemas.auth import TokenResponse
from app.schemas.two_factor import (
    ChallengeConfirmation,
    CodeConfirmation,
    FactorConfirmation,
    PasswordConfirmation,
    RecoveryCodes,
    TwoFactorSetup,
    TwoFactorStatus,
)
from app.services import two_factor


class CredentialRoute(APIRoute):
    def get_route_handler(self):
        handle = super().get_route_handler()

        async def credential_handler(request):
            try:
                response = await handle(request)
            except RequestValidationError:
                raise HTTPException(422, "Invalid request", headers={"Cache-Control": "no-store"}) from None
            except HTTPException as error:
                error.headers = {**(error.headers or {}), "Cache-Control": "no-store"}
                raise
            response.headers["Cache-Control"] = "no-store"
            return response

        return credential_handler


router = APIRouter(prefix="/auth/2fa", tags=["auth"], route_class=CredentialRoute)
Database = Annotated[AsyncSession, Depends(get_db)]
CurrentUser = Annotated[User, Depends(get_current_user)]


@router.get("", response_model=TwoFactorStatus)
async def get_status(user: CurrentUser, db: Database):
    state = await db.get(UserTwoFactor, user.id)
    enabled = bool(state and state.enabled)
    return TwoFactorStatus(enabled=enabled, recovery_codes_remaining=len(state.recovery_hashes) if enabled else 0)


@router.post("/setup", response_model=TwoFactorSetup)
async def setup(body: PasswordConfirmation, user: CurrentUser, db: Database):
    return await two_factor.begin_setup(db, user.id, body.password.get_secret_value())


@router.post("/enable", response_model=RecoveryCodes)
async def enable(body: CodeConfirmation, user: CurrentUser, db: Database):
    return await two_factor.enable(db, user.id, body.code.get_secret_value())


@router.post("/recovery-codes", response_model=RecoveryCodes)
async def recovery_codes(body: FactorConfirmation, user: CurrentUser, db: Database):
    return await two_factor.regenerate(db, user.id, body.password.get_secret_value(), body.code.get_secret_value())


@router.post("/disable", status_code=204)
async def disable(body: FactorConfirmation, user: CurrentUser, db: Database):
    await two_factor.disable(db, user.id, body.password.get_secret_value(), body.code.get_secret_value())
    return Response(status_code=204)


@router.post("/challenge", response_model=TokenResponse)
async def solve_challenge(body: ChallengeConfirmation, db: Database):
    return await two_factor.complete_challenge(db, body.challenge_token.get_secret_value(), body.code.get_secret_value())

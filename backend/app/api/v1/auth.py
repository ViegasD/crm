from typing import Annotated

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.two_factor import CredentialRoute
from app.core.database import get_db
from app.schemas.auth import LoginRequest, RefreshRequest, TokenResponse
from app.schemas.two_factor import LoginChallenge
from app.schemas.user import UserCreate, UserOut
from app.services import auth_service, two_factor

router = APIRouter(prefix="/auth", tags=["auth"], route_class=CredentialRoute)


@router.post("/register", response_model=UserOut, status_code=201)
async def register(body: UserCreate, db: Annotated[AsyncSession, Depends(get_db)]):
    user = await auth_service.register(db, body.name, body.email, body.password)
    return user


@router.post("/login", response_model=TokenResponse | LoginChallenge)
async def login(body: LoginRequest, db: Annotated[AsyncSession, Depends(get_db)]):
    return await two_factor.password_login(db, body.email, body.password)


@router.post("/refresh", response_model=TokenResponse)
async def refresh(body: RefreshRequest, db: Annotated[AsyncSession, Depends(get_db)]):
    return await two_factor.refresh_session(db, body.refresh_token)

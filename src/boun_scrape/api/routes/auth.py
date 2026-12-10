"""Authentication endpoints: login and current-session identity."""

import asyncio

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.security import OAuth2PasswordRequestForm
from pydantic import BaseModel

from boun_scrape.api.auth import (
    ADMIN_COOKIE_NAME,
    create_jwt_token,
    get_current_user,
    verify_password,
)
from boun_scrape.api.deps import get_settings_dep
from boun_scrape.api.rate_limit import login_rate_limit_dep
from boun_scrape.config import Settings

router = APIRouter(prefix="/auth", tags=["Auth"])


class Token(BaseModel):
    access_token: str
    token_type: str


class UserInfo(BaseModel):
    username: str


def _is_https_request(request: Request) -> bool:
    forwarded_proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    if forwarded_proto:
        return forwarded_proto == "https"
    return request.url.scheme.lower() == "https"


@router.post("/login", response_model=Token, dependencies=[Depends(login_rate_limit_dep)])
async def login(
    request: Request,
    response: Response,
    form_data: OAuth2PasswordRequestForm = Depends(),
    settings: Settings = Depends(get_settings_dep),
):
    input_user = (form_data.username or "").strip()
    input_pwd = (form_data.password or "").strip()

    if input_user.lower() != settings.admin_user.lower() or not await asyncio.to_thread(
        verify_password, input_pwd, settings.admin_password_hash
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect username or password",
            headers={"WWW-Authenticate": "Bearer"},
        )

    access_token = create_jwt_token({"sub": settings.admin_user}, settings.jwt_secret_key)
    response.set_cookie(
        key=ADMIN_COOKIE_NAME,
        value=access_token,
        httponly=True,
        samesite="strict",
        secure=_is_https_request(request),
        path="/",
        max_age=86400,
    )
    return {"access_token": access_token, "token_type": "bearer"}


@router.post("/logout")
async def logout(request: Request, response: Response):
    response.delete_cookie(
        key=ADMIN_COOKIE_NAME,
        path="/",
        httponly=True,
        samesite="strict",
        secure=_is_https_request(request),
    )
    return {"status": "logged_out"}


@router.get("/me", response_model=UserInfo)
async def get_me(current_user: str = Depends(get_current_user)):
    return {"username": current_user}

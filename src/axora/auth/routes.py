"""Auth HTTP endpoints: signup / login / logout / me."""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, Field

from axora.auth.deps import COOKIE_NAME, auth_service, current_account
from axora.auth.security import create_token
from axora.auth.service import Account
from axora.config import settings

_EMAIL_RE = r"^[^@\s]+@[^@\s]+\.[^@\s]+$"

logger = logging.getLogger("axora.auth")

router = APIRouter(prefix="/auth", tags=["Authentication"])


class SignupRequest(BaseModel):
    email: str = Field(min_length=3, max_length=320, pattern=_EMAIL_RE)
    password: str = Field(min_length=8, max_length=200)
    display_name: str | None = Field(default=None, max_length=200)


class LoginRequest(BaseModel):
    email: str = Field(min_length=3, max_length=320)
    password: str


class AccountOut(BaseModel):
    id: str
    email: str
    display_name: str | None
    role: str
    created_at: str | None


def _account_out(account: Account) -> AccountOut:
    return AccountOut(
        id=account.id,
        email=account.email,
        display_name=account.display_name,
        role=account.role,
        created_at=account.created_at.isoformat() if account.created_at else None,
    )


def _set_session_cookie(response: Response, account: Account) -> None:
    token = create_token(account.id, account.role, settings.AUTH_SECRET_KEY, settings.AUTH_TOKEN_TTL_SECONDS)
    response.set_cookie(
        COOKIE_NAME,
        token,
        max_age=settings.AUTH_TOKEN_TTL_SECONDS,
        httponly=True,
        samesite="lax",
        secure=False,  # HTTPS à activer en production derrière reverse proxy
    )


@router.post("/signup", response_model=AccountOut, status_code=status.HTTP_201_CREATED)
async def signup(payload: SignupRequest, response: Response) -> AccountOut:
    try:
        account = await auth_service.signup(payload.email, payload.password, payload.display_name)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    # Provisioning tenant + crédits essai : branché par le module tenants/billing
    # via events — ici on retourne le compte, le TenantManager provisionne au 1er usage.
    _set_session_cookie(response, account)
    return _account_out(account)


@router.post("/login", response_model=AccountOut)
async def login(payload: LoginRequest, response: Response) -> AccountOut:
    account = await auth_service.authenticate(payload.email, payload.password)
    if account is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Email ou mot de passe incorrect.")
    # AX-14: accept pending org invites for this email (no-op when the
    # control-plane org schema is absent, e.g. legacy installs).
    try:
        from axora.orgs.service import org_service
        await org_service.accept_pending_invites(account)
    except Exception:  # noqa: BLE001 — invites must never block login
        logger.exception("invite acceptance failed for %s", account.id)
    _set_session_cookie(response, account)
    return _account_out(account)


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(response: Response) -> Response:
    response.delete_cookie(COOKIE_NAME)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/me", response_model=AccountOut)
async def me(account: Account = Depends(current_account)) -> AccountOut:
    return _account_out(account)

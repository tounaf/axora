"""FastAPI dependencies: resolve the current account from the session token."""

from __future__ import annotations

from fastapi import Depends, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from axora.auth.security import decode_token
from axora.auth.service import Account, AuthService
from axora.config import settings
from axora.platform.control_db import get_control_session

COOKIE_NAME = "axora_session"


def _extract_token(request: Request) -> str | None:
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return request.cookies.get(COOKIE_NAME)


async def current_account(request: Request) -> Account:
    """Resolve the authenticated account or raise 401."""
    token = _extract_token(request)
    if not token:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentification requise.")
    payload = decode_token(token, settings.AUTH_SECRET_KEY)
    if not payload or not payload.get("sub"):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Session invalide ou expirée.")
    account = await auth_service.get_account(payload["sub"])
    if account is None or not account.is_active:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Compte introuvable ou désactivé.")
    return account


async def require_admin(account: Account = Depends(current_account)) -> Account:
    if not account.is_admin:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Accès réservé aux administrateurs.")
    return account


# Shared service instance (stateless — sessions come from the pool)
auth_service = AuthService()

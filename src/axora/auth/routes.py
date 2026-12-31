"""Auth HTTP endpoints: signup / login / logout / me."""

from __future__ import annotations

import logging
import secrets

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.responses import RedirectResponse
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
async def logout() -> Response:
    # NB : retourner une Response construite ici — un `return Response(...)`
    # ne recopie PAS les cookies de la réponse injectée (delete_cookie
    # silencieusement perdu → l'utilisateur restait connecté).
    resp = Response(status_code=status.HTTP_204_NO_CONTENT)
    resp.delete_cookie(COOKIE_NAME)
    return resp


@router.get("/me", response_model=AccountOut)
async def me(account: Account = Depends(current_account)) -> AccountOut:
    return _account_out(account)


# ---------------------------------------------------------------------------
# OAuth2/OIDC — « Continuer avec Google » (LinkedIn/GitHub : même pattern,
# activer via leurs credentials Settings).
# ---------------------------------------------------------------------------

_OAUTH_STATE_COOKIE = "axora_oauth_state"
_OAUTH_STATE_TTL = 600  # 10 min


def _oauth_base_url(request: Request) -> str:
    if settings.OAUTH_BASE_URL:
        return settings.OAUTH_BASE_URL.rstrip("/")
    return str(request.base_url).rstrip("/")


def _oauth_redirect_uri(request: Request, provider: str) -> str:
    return f"{_oauth_base_url(request)}/auth/oauth/{provider}/callback"


@router.get("/providers")
async def oauth_providers() -> dict:
    """Providers OAuth activés (credentials configurés) — pour l'UI."""
    from axora.auth.oauth import enabled_providers

    return {"providers": enabled_providers()}


@router.get("/oauth/{provider}/start")
async def oauth_start(provider: str, request: Request) -> RedirectResponse:
    from axora.auth.oauth import get_provider

    p = get_provider(provider)
    if p is None or not p.is_configured():
        raise HTTPException(status_code=404, detail="Provider OAuth inconnu ou non configuré.")
    state = secrets.token_urlsafe(24)
    redirect_uri = _oauth_redirect_uri(request, provider)
    resp = RedirectResponse(p.authorize_url(redirect_uri, state), status_code=302)
    resp.set_cookie(
        _OAUTH_STATE_COOKIE, state,
        max_age=_OAUTH_STATE_TTL, httponly=True, samesite="lax", secure=False,
    )
    return resp


@router.get("/oauth/{provider}/callback")
async def oauth_callback(
    provider: str, request: Request, code: str | None = None, state: str | None = None,
    error: str | None = None,
) -> RedirectResponse:
    from axora.auth.oauth import get_provider

    base = _oauth_base_url(request)
    if error or not code:
        return RedirectResponse(f"{base}/ui?auth_error=oauth_denied", status_code=302)
    p = get_provider(provider)
    if p is None or not p.is_configured():
        raise HTTPException(status_code=404, detail="Provider OAuth inconnu ou non configuré.")
    expected_state = request.cookies.get(_OAUTH_STATE_COOKIE)
    if not state or not expected_state or not secrets.compare_digest(state, expected_state):
        return RedirectResponse(f"{base}/ui?auth_error=state", status_code=302)
    try:
        identity = await p.exchange(code, _oauth_redirect_uri(request, provider))
        account = await auth_service.oauth_login_or_signup(
            provider, identity.subject, identity.email, identity.display_name,
            email_verified=identity.email_verified,
        )
    except ValueError as exc:
        from urllib.parse import quote
        return RedirectResponse(f"{base}/ui?auth_error={quote(str(exc))}", status_code=302)
    except Exception:  # noqa: BLE001 — provider HTTP errors
        logger.exception("OAuth %s exchange failed", provider)
        return RedirectResponse(f"{base}/ui?auth_error=exchange", status_code=302)
    # Même provisioning qu'au login : accepter les invitations en attente.
    try:
        from axora.orgs.service import org_service
        await org_service.accept_pending_invites(account)
    except Exception:  # noqa: BLE001
        logger.exception("invite acceptance failed for %s", account.id)
    resp = RedirectResponse(f"{base}/ui", status_code=302)
    resp.delete_cookie(_OAUTH_STATE_COOKIE)
    _set_session_cookie(resp, account)
    return resp

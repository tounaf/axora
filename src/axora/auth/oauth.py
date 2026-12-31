"""OAuth2/OIDC providers — registry pattern.

Ajouter un provider = 1 classe + ses credentials dans Settings.
Chaque provider normalise le profil distant en `OAuthIdentity`,
le reste (find-or-create account, session cookie, redirect) est
commun dans auth/routes.py.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol

import httpx

from axora.config import settings


@dataclass
class OAuthIdentity:
    """Profil normalisé renvoyé par un provider OAuth."""

    provider: str
    subject: str
    email: str
    display_name: str | None = None
    email_verified: bool = False
    raw: dict[str, Any] = field(default_factory=dict)


class OAuthProvider(Protocol):
    name: str

    def is_configured(self) -> bool: ...
    def authorize_url(self, redirect_uri: str, state: str) -> str: ...
    async def exchange(self, code: str, redirect_uri: str) -> OAuthIdentity: ...


class GoogleProvider:
    """Google OIDC (openid + email + profile)."""

    name = "google"
    _AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
    _TOKEN_URL = "https://oauth2.googleapis.com/token"
    _USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"

    def is_configured(self) -> bool:
        return bool(settings.OAUTH_GOOGLE_CLIENT_ID and settings.OAUTH_GOOGLE_CLIENT_SECRET)

    def authorize_url(self, redirect_uri: str, state: str) -> str:
        from urllib.parse import urlencode

        return self._AUTH_URL + "?" + urlencode({
            "client_id": settings.OAUTH_GOOGLE_CLIENT_ID,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": "openid email profile",
            "state": state,
            "access_type": "online",
            "prompt": "select_account",
        })

    async def exchange(self, code: str, redirect_uri: str) -> OAuthIdentity:
        async with httpx.AsyncClient(timeout=15) as client:
            token_resp = await client.post(self._TOKEN_URL, data={
                "code": code,
                "client_id": settings.OAUTH_GOOGLE_CLIENT_ID,
                "client_secret": settings.OAUTH_GOOGLE_CLIENT_SECRET,
                "redirect_uri": redirect_uri,
                "grant_type": "authorization_code",
            })
            token_resp.raise_for_status()
            access_token = token_resp.json().get("access_token")
            if not access_token:
                raise ValueError("Réponse token Google invalide.")
            info_resp = await client.get(
                self._USERINFO_URL,
                headers={"Authorization": f"Bearer {access_token}"},
            )
            info_resp.raise_for_status()
            info = info_resp.json()
        email = (info.get("email") or "").strip().lower()
        if not email:
            raise ValueError("Google n'a pas fourni d'adresse email.")
        name = info.get("name") or " ".join(
            p for p in (info.get("given_name"), info.get("family_name")) if p
        ) or None
        return OAuthIdentity(
            provider=self.name,
            subject=str(info.get("sub") or ""),
            email=email,
            display_name=name,
            email_verified=bool(info.get("email_verified")),
            raw=info,
        )


# Registry — ajouter LinkedIn/GitHub ici + leurs champs Settings.
PROVIDERS: dict[str, OAuthProvider] = {
    "google": GoogleProvider(),
}


def get_provider(name: str) -> OAuthProvider | None:
    return PROVIDERS.get(name)


def enabled_providers() -> list[str]:
    return [p.name for p in PROVIDERS.values() if p.is_configured()]

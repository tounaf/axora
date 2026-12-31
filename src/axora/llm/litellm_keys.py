"""Client admin LiteLLM Proxy — virtual keys par tenant.

Provisionne des clés virtuelles avec budget (max_budget +
budget_duration) et suit la dépense réelle côté gateway.

La clé virtuelle obtenue se stocke ensuite dans `llm_credentials`
(scope=tenant, provider="openai-compatible") : le CredentialResolver la
résout automatiquement pour les requêtes de ce compte — aucun autre
changement de code nécessaire.

POC : pas de cache, pas de retry agressif — la gateway est interne.
"""

from __future__ import annotations

import logging
from typing import Any

import httpx

from axora.config import settings

logger = logging.getLogger("axora.llm.litellm_keys")


class LiteLLMError(RuntimeError):
    pass


class LiteLLMAdminClient:
    """Wrapper minimal de l'API admin LiteLLM Proxy (/key/*, /spend/*)."""

    def __init__(
        self,
        base_url: str | None = None,
        master_key: str | None = None,
        timeout: float = 15.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._base_url = (base_url or settings.LITELLM_BASE_URL).rstrip("/")
        self._master_key = master_key or settings.LITELLM_MASTER_KEY
        self._timeout = timeout
        self._transport = transport

    @property
    def configured(self) -> bool:
        return bool(self._base_url and self._master_key)

    @property
    def base_url(self) -> str:
        return self._base_url

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._master_key}",
            "Content-Type": "application/json",
        }

    async def _request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if not self.configured:
            raise LiteLLMError("LiteLLM non configuré (LITELLM_BASE_URL / LITELLM_MASTER_KEY).")
        url = f"{self._base_url}{path}"
        async with httpx.AsyncClient(
            timeout=self._timeout, transport=self._transport
        ) as client:
            if method.upper() == "GET":
                resp = await client.get(url, headers=self._headers(), params=params or payload)
            else:
                resp = await client.request(method, url, headers=self._headers(), json=payload)
        if resp.status_code >= 400:
            raise LiteLLMError(f"LiteLLM {method} {path} → {resp.status_code}: {resp.text[:300]}")
        try:
            return resp.json()
        except ValueError:
            return {}

    async def generate_key(
        self,
        *,
        alias: str,
        max_budget: float | None = None,
        budget_duration: str | None = None,
        models: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Crée une virtual key. Retourne la réponse LiteLLM (contient `key`).

        budget_duration : "30d", "1h", None = global.
        models : restreindre la clé à certains model_name de la gateway.
        """
        payload: dict[str, Any] = {"key_alias": alias}
        if max_budget is not None:
            payload["max_budget"] = max_budget
        if budget_duration:
            payload["budget_duration"] = budget_duration
        if models:
            payload["models"] = models
        if metadata:
            payload["metadata"] = metadata
        data = await self._request("POST", "/key/generate", payload)
        logger.info("LiteLLM key générée : alias=%s budget=%s", alias, max_budget)
        return data

    async def update_key(
        self,
        key: str,
        *,
        max_budget: float | None = None,
        budget_duration: str | None = None,
    ) -> dict[str, Any]:
        """Met à jour une virtual key existante (budget, durée…)."""
        payload: dict[str, Any] = {"key": key}
        if max_budget is not None:
            payload["max_budget"] = max_budget
        if budget_duration:
            payload["budget_duration"] = budget_duration
        data = await self._request("POST", "/key/update", payload)
        logger.info("LiteLLM key mise à jour : budget=%s duration=%s", max_budget, budget_duration)
        return data

    async def delete_key(self, key: str) -> bool:
        """Révoque une virtual key (suppression définitive)."""
        await self._request("POST", "/key/delete", {"keys": [key]})
        return True

    async def key_info(self, key: str) -> dict[str, Any]:
        """Infos d'une clé : spend, budget, expiration, modèles autorisés."""
        return await self._request("GET", "/key/info", params={"key": key})

    async def spend_logs(self, *, limit: int = 50) -> dict[str, Any]:
        """Logs de dépense agrégés (par clé/user/team) — reporting coût réel."""
        return await self._request("GET", "/spend/logs", params={"limit": limit})


litellm_admin = LiteLLMAdminClient()

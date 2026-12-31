"""Routage LLM dynamique — par type de tâche + fallback en cascade.

Activé uniquement si `settings.LLM_ROUTING` (JSON) est renseigné :

    {
      "default": {"provider": "gemini", "model": "gemini-3.5-flash-lite"},
      "by_task": {"compaction": {"provider": "groq"}},
      "fallback": ["groq", "openai", "mock"]
    }

Chaque entrée = "provider" ou {provider, model?, api_key?, base_url?}.
La chaîne pour une tâche = by_task[tâche] (ou default) puis fallback[].

Credentials : table llm_credentials (scope tenant:<account_id> puis
plan:<plan>) prime sur les variables d'environnement.

Détection d'échec : les adaptateurs dégradent en Mock en interne et
incrémentent `degraded_calls` — le router compare le compteur avant/après
et tente le provider suivant quand il a monté.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from axora.config import settings
from axora.llm.credentials import credential_resolver
from axora.llm.provider import (
    GeminiLLMAdapter,
    GroqLLMAdapter,
    MockLLMAdapter,
    NvidiaLLMAdapter,
    OllamaLLMAdapter,
    OpenAILLMAdapter,
    OpenAICompatLLMAdapter,
)

logger = logging.getLogger("axora.llm.router")

_ADAPTER_CLASSES = {
    "gemini": GeminiLLMAdapter,
    "google": GeminiLLMAdapter,
    "groq": GroqLLMAdapter,
    "nvidia": NvidiaLLMAdapter,
    "ollama": OllamaLLMAdapter,
    "openai": OpenAILLMAdapter,
    "openai-compatible": OpenAICompatLLMAdapter,
    "openai_compat": OpenAICompatLLMAdapter,
    "custom": OpenAICompatLLMAdapter,
    "mock": MockLLMAdapter,
}


def routing_enabled() -> bool:
    return bool((settings.LLM_ROUTING or "").strip())


def parse_routing() -> dict[str, Any]:
    """Parse LLM_ROUTING ; retourne {} si absent/invalide (fail-safe → statique)."""
    raw = (settings.LLM_ROUTING or "").strip()
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        logger.error("LLM_ROUTING JSON invalide : %s — fallback mode statique", exc)
        return {}
    return data if isinstance(data, dict) else {}


def _normalize_entry(entry: Any) -> dict[str, Any]:
    """'groq' → {'provider':'groq'} ; dict → complété."""
    if isinstance(entry, str):
        return {"provider": entry}
    if isinstance(entry, dict):
        return dict(entry)
    return {}


def chain_for_task(task: str, routing: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Retourne la liste ordonnée de routes {provider, model?, api_key?, base_url?}."""
    routing = routing if routing is not None else parse_routing()
    if not routing:
        return [{"provider": settings.LLM_PROVIDER}]

    by_task = routing.get("by_task") or {}
    primary = _normalize_entry(by_task.get(task) or routing.get("default") or {"provider": settings.LLM_PROVIDER})
    chain = [primary]
    for fb in routing.get("fallback") or []:
        entry = _normalize_entry(fb)
        if entry.get("provider") and entry["provider"].lower() != primary.get("provider", "").lower():
            chain.append(entry)
    if not chain:
        chain = [{"provider": "mock"}]
    return chain


async def _resolve_scope(account_id: str | None, plan: str | None) -> tuple[str | None, str | None]:
    """Account_id via ContextVar caller ; plan via billing si absent."""
    if account_id is None:
        try:
            from axora.orgs.tools import caller_account_id
            account_id = caller_account_id.get()
        except Exception:  # noqa: BLE001
            pass
    if plan is None and account_id:
        try:
            from axora.billing.service import billing_service
            sub = await billing_service.subscription(account_id)
            plan = (sub or {}).get("plan")
        except Exception:  # noqa: BLE001
            pass
    return account_id, plan


async def build_adapter(route: dict[str, Any], account_id: str | None = None, plan: str | None = None):
    """Instancie l'adaptateur d'une route avec overrides éventuels.

    Priorité des credentials : route explicite (api_key dans LLM_ROUTING)
    → table llm_credentials (tenant puis plan) → env via constructeur.
    """
    provider = (route.get("provider") or settings.LLM_PROVIDER).lower()
    cls = _ADAPTER_CLASSES.get(provider, MockLLMAdapter)

    api_key = route.get("api_key")
    model = route.get("model")
    base_url = route.get("base_url")

    if cls is not MockLLMAdapter:
        account_id, plan = await _resolve_scope(account_id, plan)
        overrides = await credential_resolver.resolve(provider, account_id, plan)
        api_key = api_key or overrides.get("api_key")
        base_url = base_url or overrides.get("base_url")
        model = model or overrides.get("model")

    kwargs: dict[str, Any] = {}
    if api_key:
        kwargs["api_key"] = api_key
    if model:
        kwargs["model"] = model
    if base_url and provider not in ("openai", "mock"):
        kwargs["base_url"] = base_url
    try:
        return cls(**kwargs)
    except TypeError:
        # Provider sans base_url (openai) ou signature inattendue
        kwargs.pop("base_url", None)
        return cls(**kwargs)


class RoutedLLMAdapter:
    """LLMAdapter-compatible : délègue à la chaîne de routes pour une tâche.

    `decide()` = tâche "chat" par défaut ; `decide_for_task()` explicite
    (compaction, extraction…). `degraded_calls` suit la convention des
    autres adaptateurs pour que la boucle agent flagge le contexte.
    """

    def __init__(self, default_task: str = "chat") -> None:
        self._default_task = default_task
        self._last_route: dict[str, Any] | None = None
        self.degraded_calls = 0

    @property
    def provider_name(self) -> str:
        return (self._last_route or {}).get("provider") or settings.LLM_PROVIDER

    @property
    def model_name(self) -> str:
        return (self._last_route or {}).get("model") or settings.LLM_MODEL

    async def decide(
        self,
        prompt: str,
        tools_schema: list[dict[str, Any]] | None = None,
        system_instruction: str | None = None,
        task: str | None = None,
    ):
        return await self.decide_for_task(
            task or self._default_task, prompt, tools_schema, system_instruction
        )

    async def decide_for_task(
        self,
        task: str,
        prompt: str,
        tools_schema: list[dict[str, Any]] | None = None,
        system_instruction: str | None = None,
    ):
        chain = chain_for_task(task)
        errors: list[str] = []
        for i, route in enumerate(chain):
            provider = (route.get("provider") or "mock").lower()
            try:
                adapter = await build_adapter(route)
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{provider}: build failed ({exc})")
                continue
            before = getattr(adapter, "degraded_calls", 0)
            try:
                decision = await adapter.decide(
                    prompt=prompt,
                    tools_schema=tools_schema,
                    system_instruction=system_instruction,
                )
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{provider}: {exc}")
                logger.warning("Route LLM '%s' échouée pour task=%s : %s", provider, task, exc)
                continue
            if getattr(adapter, "degraded_calls", 0) > before:
                # L'adaptateur a lui-même dégradé en Mock → provider
                # n'a pas vraiment répondu, on tente le suivant.
                errors.append(f"{provider}: réponse dégradée (mock)")
                logger.warning("Route LLM '%s' dégradée pour task=%s", provider, task)
                continue
            self._last_route = {**route, "provider": provider}
            if i > 0:
                self.degraded_calls += 1
                logger.info("Route LLM : task=%s servi par '%s' (fallback #%d)", task, provider, i)
            return decision

        # Dernier recours : Mock explicite (comportement dégradé flaggé)
        logger.error("Toutes les routes LLM ont échoué (task=%s) : %s", task, "; ".join(errors))
        self.degraded_calls += 1
        mock = MockLLMAdapter()
        return await mock.decide(
            prompt=prompt, tools_schema=tools_schema, system_instruction=system_instruction
        )


def get_llm_adapter_routed(default_task: str = "chat"):
    """Factory : RoutedLLMAdapter si LLM_ROUTING configuré, sinon statique."""
    if routing_enabled():
        logger.info("LLM routing dynamique activé : %s", settings.LLM_ROUTING[:200])
        return RoutedLLMAdapter(default_task=default_task)
    from axora.llm.provider import get_llm_adapter
    return get_llm_adapter()

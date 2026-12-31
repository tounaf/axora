"""Synchronisation clé LiteLLM ↔ plan d'abonnement.

Appelé après un changement de plan (AdminService.set_plan — route HTTP
/admin/accounts/{id}/plan et outil chat admin_accounts partagent ce
chemin) :

- plan avec budget (LITELLM_PLAN_BUDGETS_JSON) → virtual key dédiée
  provisionnée ou budget mis à jour, stockée dans llm_credentials
  (scope=tenant, provider="openai-compatible") — résolue automatiquement
  par le CredentialResolver.
- plan sans budget (trial, ou plan non listé) → clé révoquée et
  credential supprimé → retour au routing env partagé.

Best-effort : l'appelant attrape les exceptions — un changement de plan
ne doit jamais échouer à cause de la gateway.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from axora.config import settings
from axora.llm.credentials import credential_resolver
from axora.llm.litellm_keys import LiteLLMAdminClient, LiteLLMError

logger = logging.getLogger("axora.llm.litellm_sync")

GATEWAY_PROVIDER = "openai-compatible"


def _budgets() -> dict[str, float]:
    try:
        data = json.loads(settings.LITELLM_PLAN_BUDGETS_JSON or "{}")
    except json.JSONDecodeError:
        logger.error("LITELLM_PLAN_BUDGETS_JSON invalide — sync désactivée")
        return {}
    return {str(k).lower(): float(v) for k, v in data.items() if v}


async def sync_tenant_litellm(
    account_id: str,
    plan: str | None,
    *,
    email: str | None = None,
    client: LiteLLMAdminClient | None = None,
    resolver: Any = None,
) -> dict[str, Any]:
    """Aligne la clé LiteLLM du tenant sur son plan.

    Retourne {"action": ..., "detail": ...} pour audit/log.
    Lève LiteLLMError sur échec gateway (à attraper par l'appelant).
    """
    admin = client or LiteLLMAdminClient()
    creds = resolver or credential_resolver
    if not admin.configured:
        return {"action": "skipped", "detail": "LiteLLM non configuré"}
    budgets = _budgets()
    if not budgets:
        return {"action": "skipped", "detail": "LITELLM_PLAN_BUDGETS_JSON vide"}
    budget = budgets.get((plan or "").lower())

    if budget is None:
        # Plan sans clé dédiée → révoquer si un credential gateway existe.
        existing = await creds.resolve(GATEWAY_PROVIDER, account_id=account_id)
        key = (existing or {}).get("api_key")
        if not key:
            return {"action": "noop", "detail": f"plan={plan or '-'} sans budget, pas de clé"}
        await admin.delete_key(key)
        await creds.delete("tenant", account_id, GATEWAY_PROVIDER)
        return {"action": "revoked", "detail": f"plan={plan or '-'} : clé LiteLLM révoquée"}

    duration = settings.LITELLM_KEY_BUDGET_DURATION or None
    existing = await creds.resolve(GATEWAY_PROVIDER, account_id=account_id)
    key = (existing or {}).get("api_key")

    if key:
        await admin.update_key(key, max_budget=budget, budget_duration=duration)
        return {"action": "updated", "detail": f"budget ${budget}/{duration or '-'}"}

    data = await admin.generate_key(
        alias=f"tenant-{account_id}",
        max_budget=budget,
        budget_duration=duration,
        metadata={"axora_account_id": account_id, "plan": plan, "email": email},
    )
    new_key = data.get("key")
    if not new_key:
        raise LiteLLMError(f"Réponse LiteLLM sans 'key' : {data}")
    await creds.set(
        scope="tenant",
        scope_key=account_id,
        provider=GATEWAY_PROVIDER,
        api_key=new_key,
        base_url=admin.base_url,
    )
    return {"action": "provisioned", "detail": f"clé créée budget ${budget}/{duration or '-'}"}

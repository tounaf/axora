#!/usr/bin/env python3
"""Provisionne une virtual key LiteLLM pour un tenant Axora.

Usage :
    PYTHONPATH=src CONTROL_PLANE_DATABASE_URL=sqlite+aiosqlite:///data/control.db \
    LITELLM_BASE_URL=http://127.0.0.1:4000 LITELLM_MASTER_KEY=sk-... \
    python scripts/provision_litellm_key.py <account_id> [--budget 20] [--duration 30d]

Effet :
  1. POST /key/generate sur LiteLLM (alias=tenant-<account_id>, budget).
  2. La clé virtuelle est stockée dans llm_credentials
     (scope=tenant, provider="openai-compatible") — le CredentialResolver
     la résout automatiquement pour ce compte.

Prérequis : LLM_ROUTING pointe vers la gateway, ex. :
  {"default":{"provider":"openai-compatible",
              "base_url":"http://litellm:4000",
              "model":"gemini-flash-lite"},
   "fallback":["gemini","mock"]}
"""

from __future__ import annotations

import argparse
import asyncio
import sys

from axora.llm.credentials import credential_resolver
from axora.llm.litellm_keys import LiteLLMAdminClient, LiteLLMError

# Provider sous lequel la clé virtuelle est enregistrée : doit correspondre
# au provider utilisé par LLM_ROUTING pour joindre la gateway.
GATEWAY_PROVIDER = "openai-compatible"


async def provision(account_id: str, budget: float | None, duration: str | None) -> int:
    client = LiteLLMAdminClient()
    if not client.configured:
        print("ERREUR: LITELLM_BASE_URL et LITELLM_MASTER_KEY requis.", file=sys.stderr)
        return 2

    alias = f"tenant-{account_id}"
    try:
        data = await client.generate_key(
            alias=alias,
            max_budget=budget,
            budget_duration=duration,
            metadata={"axora_account_id": account_id},
        )
    except LiteLLMError as exc:
        print(f"ERREUR LiteLLM: {exc}", file=sys.stderr)
        return 1

    key = data.get("key")
    if not key:
        print(f"ERREUR: réponse LiteLLM sans 'key' : {data}", file=sys.stderr)
        return 1

    await credential_resolver.set(
        scope="tenant",
        scope_key=account_id,
        provider=GATEWAY_PROVIDER,
        api_key=key,
        base_url=client.base_url,
    )
    print(f"OK clé virtuelle '{alias}' provisionnée pour le tenant {account_id}")
    print(f"   budget={budget or 'illimité'} duration={duration or 'global'}")
    print(f"   stockée dans llm_credentials (provider={GATEWAY_PROVIDER})")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Provisionne une clé LiteLLM pour un tenant Axora")
    parser.add_argument("account_id", help="ID du compte Axora (tenant)")
    parser.add_argument("--budget", type=float, default=None, help="Budget max en USD (ex. 20)")
    parser.add_argument("--duration", default=None, help="Fenêtre budget : 30d, 1h… (défaut: global)")
    args = parser.parse_args()
    return asyncio.run(provision(args.account_id, args.budget, args.duration))


if __name__ == "__main__":
    sys.exit(main())

"""Credentials LLM par scope — control plane.

Permet de surcharger par tenant (account_id) ou par plan
(trial/standard/pro) la clé API / base_url / modèle d'un provider,
sans toucher aux variables d'environnement. Ordre de résolution :

    tenant:<account_id>  →  plan:<plan>  →  variables d'environnement

La table est optionnelle : vide = comportement 100 % env (rétrocompatible).
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from sqlalchemy import Column, DateTime, MetaData, String, Table, delete, select

from axora.platform.control_db import ControlSessionLocal, engine as control_engine

metadata = MetaData()

llm_credentials_table = Table(
    "llm_credentials",
    metadata,
    Column("scope", String(16), primary_key=True),        # tenant|plan
    Column("scope_key", String(64), primary_key=True),    # account_id ou plan
    Column("provider", String(40), primary_key=True),     # gemini|groq|openai|…
    Column("api_key", String(500), nullable=True),
    Column("base_url", String(300), nullable=True),
    Column("model", String(120), nullable=True),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
)


async def ensure_llm_credentials_schema(engine=None) -> None:
    target = engine or control_engine
    async with target.begin() as conn:
        await conn.run_sync(lambda c: llm_credentials_table.create(c, checkfirst=True))


class CredentialResolver:
    """Résout les overrides de credentials pour un provider donné.

    `account_id` vient du ContextVar caller (peuplé par la couche API) ;
    `plan` est optionnel (abonnement billing) — injecté par l'appelant
    ou résolu via billing_service si non fourni.
    """

    def __init__(self, session_factory=ControlSessionLocal, engine=None) -> None:
        self._session_factory = session_factory
        self._engine = engine

    async def resolve(
        self,
        provider: str,
        account_id: str | None = None,
        plan: str | None = None,
    ) -> dict[str, str]:
        """Retourne {api_key?, base_url?, model?} — vide si pas d'override."""
        provider = provider.lower()
        scopes: list[tuple[str, str]] = []
        if account_id:
            scopes.append(("tenant", account_id))
        if plan:
            scopes.append(("plan", plan))
        if not scopes:
            return {}
        await ensure_llm_credentials_schema(self._engine)
        async with self._session_factory() as session:
            for scope, key in scopes:
                row = (
                    await session.execute(
                        select(llm_credentials_table).where(
                            llm_credentials_table.c.scope == scope,
                            llm_credentials_table.c.scope_key == key,
                            llm_credentials_table.c.provider == provider,
                        )
                    )
                ).mappings().first()
                if row is not None:
                    return {
                        k: row[k]
                        for k in ("api_key", "base_url", "model")
                        if row[k]
                    }
        return {}

    # ---------- CRUD (backoffice) ----------

    async def list(self, scope: str | None = None) -> list[dict[str, Any]]:
        await ensure_llm_credentials_schema(self._engine)
        q = select(llm_credentials_table).order_by(
            llm_credentials_table.c.scope, llm_credentials_table.c.scope_key,
            llm_credentials_table.c.provider,
        )
        if scope:
            q = q.where(llm_credentials_table.c.scope == scope)
        async with self._session_factory() as session:
            rows = (await session.execute(q)).mappings().all()
        return [
            {
                "scope": r["scope"], "scope_key": r["scope_key"], "provider": r["provider"],
                "api_key_set": bool(r["api_key"]),
                "base_url": r["base_url"], "model": r["model"],
                "updated_at": r["updated_at"].isoformat() if r["updated_at"] else None,
            }
            for r in rows
        ]

    async def set(
        self,
        scope: str,
        scope_key: str,
        provider: str,
        api_key: str | None = None,
        base_url: str | None = None,
        model: str | None = None,
    ) -> None:
        if scope not in ("tenant", "plan"):
            raise ValueError("scope doit être 'tenant' ou 'plan'.")
        if scope == "plan" and scope_key not in ("trial", "standard", "pro"):
            raise ValueError("scope_key plan invalide : trial|standard|pro.")
        await ensure_llm_credentials_schema(self._engine)
        now = datetime.now(timezone.utc)
        async with self._session_factory() as session:
            existing = (
                await session.execute(
                    select(llm_credentials_table.c.provider).where(
                        llm_credentials_table.c.scope == scope,
                        llm_credentials_table.c.scope_key == scope_key,
                        llm_credentials_table.c.provider == provider.lower(),
                    )
                )
            ).first()
            values = {"updated_at": now}
            for k, v in (("api_key", api_key), ("base_url", base_url), ("model", model)):
                if v is not None:
                    values[k] = v
            if existing:
                await session.execute(
                    llm_credentials_table.update()
                    .where(
                        llm_credentials_table.c.scope == scope,
                        llm_credentials_table.c.scope_key == scope_key,
                        llm_credentials_table.c.provider == provider.lower(),
                    )
                    .values(**values)
                )
            else:
                await session.execute(
                    llm_credentials_table.insert().values(
                        scope=scope, scope_key=scope_key, provider=provider.lower(),
                        created_at=now, **values,
                    )
                )
            await session.commit()

    async def delete(self, scope: str, scope_key: str, provider: str) -> bool:
        await ensure_llm_credentials_schema(self._engine)
        async with self._session_factory() as session:
            result = await session.execute(
                delete(llm_credentials_table).where(
                    llm_credentials_table.c.scope == scope,
                    llm_credentials_table.c.scope_key == scope_key,
                    llm_credentials_table.c.provider == provider.lower(),
                )
            )
            await session.commit()
            return (result.rowcount or 0) > 0


credential_resolver = CredentialResolver()

"""AdminService — logique backoffice partagée HTTP routes ↔ outils chat.

Toutes les méthodes d'écriture prennent `admin: Account` (le platform
admin à l'origine de l'action) et écrivent dans `admin_audit_log`.
La vérification `is_admin` est faite par l'appelant (require_admin pour
HTTP, tools pour le chat) — ce service suppose un admin légitime.
"""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import func, select

from axora.auth.deps import auth_service
from axora.auth.service import Account, accounts_table
from axora.billing.service import billing_service
from axora.orgs.models import organizations_table, organization_members_table, projects_table
from axora.payments.models import payments_table
from axora.platform.control_db import ControlSessionLocal, engine as control_engine
from axora.billing.models import ensure_billing_schema
from axora.orgs.models import ensure_org_schema
from axora.payments.models import ensure_payments_schema

logger = logging.getLogger("axora.admin.service")


class AdminError(Exception):
    """Erreur métier backoffice (compte introuvable, action interdite…)."""


class AdminService:
    def __init__(self, session_factory=ControlSessionLocal, engine=None, auth=None, billing=None, llm_creds=None, litellm_sync=None) -> None:
        self._session_factory = session_factory
        self._engine = engine
        self._auth = auth
        self._billing = billing
        self._llm_creds = llm_creds
        self._litellm_sync = litellm_sync

    @property
    def _auth_service(self):
        return self._auth or auth_service

    @property
    def _billing_service(self):
        return self._billing or billing_service

    async def _ensure(self) -> None:
        engine = self._engine or control_engine
        await ensure_billing_schema(engine)
        await ensure_org_schema(engine)
        await ensure_payments_schema(engine)

    # ---------- Lectures ----------

    async def stats(self) -> dict[str, Any]:
        await self._ensure()
        async with self._session_factory() as session:
            accounts_total = (await session.execute(select(func.count()).select_from(accounts_table))).scalar() or 0
            admins = (
                await session.execute(
                    select(func.count()).select_from(accounts_table).where(accounts_table.c.role == "admin")
                )
            ).scalar() or 0
            disabled = (
                await session.execute(
                    select(func.count()).select_from(accounts_table).where(accounts_table.c.disabled_at.is_not(None))
                )
            ).scalar() or 0
            orgs_total = (await session.execute(select(func.count()).select_from(organizations_table))).scalar() or 0
            projects_total = (await session.execute(select(func.count()).select_from(projects_table))).scalar() or 0
            members_total = (await session.execute(select(func.count()).select_from(organization_members_table))).scalar() or 0
            payments_paid = (
                await session.execute(
                    select(func.count(), func.coalesce(func.sum(payments_table.c.amount), 0)).where(
                        payments_table.c.status == "paid"
                    )
                )
            ).one()
            payments_pending = (
                await session.execute(
                    select(func.count()).select_from(payments_table).where(payments_table.c.status == "pending")
                )
            ).scalar() or 0
        accounts = await self._auth_service.list_accounts()
        plans: dict[str, int] = {}
        balances_total = 0
        for acc in accounts:
            sub = await self._billing_service.subscription(acc.id)
            plan = (sub or {}).get("plan", "trial")
            plans[plan] = plans.get(plan, 0) + 1
            balances_total += await self._billing_service.balance(acc.id)
        return {
            "accounts": {"total": accounts_total, "admins": admins, "disabled": disabled},
            "plans": plans,
            "credits_in_circulation": balances_total,
            "orgs": {"total": orgs_total, "projects": projects_total, "members": members_total},
            "payments": {
                "paid_count": payments_paid[0] or 0,
                "paid_amount": payments_paid[1] or 0,
                "pending": payments_pending,
            },
        }

    async def list_accounts(self, query: str | None = None) -> list[dict[str, Any]]:
        accounts = await self._auth_service.list_accounts()
        q = (query or "").strip().lower()
        out = []
        for acc in accounts:
            if q and q not in acc.email.lower() and q not in (acc.display_name or "").lower():
                continue
            out.append(
                {
                    "id": acc.id,
                    "email": acc.email,
                    "display_name": acc.display_name,
                    "role": acc.role,
                    "active": acc.is_active,
                    "balance": await self._billing_service.balance(acc.id),
                    "subscription": await self._billing_service.subscription(acc.id),
                    "created_at": acc.created_at.isoformat() if acc.created_at else None,
                    "disabled_at": acc.disabled_at.isoformat() if acc.disabled_at else None,
                }
            )
        return out

    async def find_account(self, ref: str) -> Account:
        """Résout un compte par id exact ou email (insensible à la casse)."""
        ref = ref.strip()
        account = await self._auth_service.get_account(ref)
        if account is not None:
            return account
        accounts = await self._auth_service.list_accounts()
        for acc in accounts:
            if acc.email.lower() == ref.lower():
                return acc
        raise AdminError(f"Compte introuvable : {ref}")

    async def account_detail(self, account_id: str) -> dict[str, Any]:
        target = await self._auth_service.get_account(account_id)
        if target is None:
            raise AdminError("Compte introuvable.")
        await self._ensure()
        async with self._session_factory() as session:
            orgs = (
                await session.execute(
                    select(organizations_table).where(organizations_table.c.owner_account_id == account_id)
                )
            ).mappings().all()
            member_rows = (
                await session.execute(
                    select(organization_members_table).where(
                        organization_members_table.c.account_id == account_id
                    )
                )
            ).mappings().all()
            org_ids = {o["id"] for o in orgs} | {m["org_id"] for m in member_rows}
            projects = []
            if org_ids:
                projects = [
                    dict(p)
                    for p in (
                        await session.execute(
                            select(projects_table).where(projects_table.c.org_id.in_(org_ids))
                        )
                    ).mappings().all()
                ]
            payments = [
                {
                    "id": p["id"], "provider": p["provider"], "pack_id": p["pack_id"],
                    "credits": p["credits"], "amount": p["amount"], "currency": p["currency"],
                    "status": p["status"],
                    "created_at": p["created_at"].isoformat() if p["created_at"] else None,
                    "paid_at": p["paid_at"].isoformat() if p["paid_at"] else None,
                }
                for p in (
                    await session.execute(
                        select(payments_table)
                        .where(payments_table.c.account_id == account_id)
                        .order_by(payments_table.c.created_at.desc())
                        .limit(20)
                    )
                ).mappings().all()
            ]
        return {
            "account": {
                "id": target.id, "email": target.email, "display_name": target.display_name,
                "role": target.role, "active": target.is_active,
                "created_at": target.created_at.isoformat() if target.created_at else None,
                "disabled_at": target.disabled_at.isoformat() if target.disabled_at else None,
            },
            "balance": await self._billing_service.balance(account_id),
            "subscription": await self._billing_service.subscription(account_id),
            "usage_events": await self._billing_service.usage_history(account_id, limit=20),
            "ledger": await self._billing_service.ledger_history(account_id, limit=20),
            "organizations": [dict(o) for o in orgs],
            "memberships": [dict(m) for m in member_rows],
            "projects": projects,
            "payments": payments,
        }

    async def payments(self, status_filter: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        await self._ensure()
        async with self._session_factory() as session:
            q = select(payments_table).order_by(payments_table.c.created_at.desc()).limit(limit)
            if status_filter:
                q = q.where(payments_table.c.status == status_filter)
            rows = (await session.execute(q)).mappings().all()
        return [
            {
                "id": p["id"], "account_id": p["account_id"], "provider": p["provider"],
                "pack_id": p["pack_id"], "credits": p["credits"], "amount": p["amount"],
                "currency": p["currency"], "status": p["status"],
                "created_at": p["created_at"].isoformat() if p["created_at"] else None,
                "paid_at": p["paid_at"].isoformat() if p["paid_at"] else None,
            }
            for p in rows
        ]

    async def orgs(self) -> list[dict[str, Any]]:
        await self._ensure()
        async with self._session_factory() as session:
            orgs = (await session.execute(select(organizations_table))).mappings().all()
            projects = (await session.execute(select(projects_table))).mappings().all()
            members = (await session.execute(select(organization_members_table))).mappings().all()
        by_org: dict[str, dict[str, int]] = {}
        for m in members:
            d = by_org.setdefault(m["org_id"], {"members": 0, "projects": 0})
            d["members"] += 1
        for p in projects:
            d = by_org.setdefault(p["org_id"], {"members": 0, "projects": 0})
            d["projects"] += 1
        return [
            {
                "id": o["id"], "name": o["name"], "owner_account_id": o["owner_account_id"],
                "created_at": o["created_at"].isoformat() if o["created_at"] else None,
                "members": by_org.get(o["id"], {}).get("members", 0),
                "projects": by_org.get(o["id"], {}).get("projects", 0),
            }
            for o in orgs
        ]

    # ---------- Écritures (toutes auditées) ----------

    async def topup(self, admin: Account, account_ref: str, amount: int, reason: str = "topup", ref_id: str | None = None) -> dict[str, Any]:
        target = await self.find_account(account_ref)
        new_balance = await self._billing_service.credit(target.id, amount, reason=reason, ref_id=ref_id)
        await self._auth_service.audit(
            admin, "account.topup", "account", target.id,
            f"+{amount} cr (reason={reason}) → solde {new_balance}",
        )
        return {"account_id": target.id, "email": target.email, "balance": new_balance}

    async def set_plan(self, admin: Account, account_ref: str, plan: str) -> dict[str, Any]:
        target = await self.find_account(account_ref)
        await self._billing_service.set_plan(target.id, plan)
        # AX-18 — synchro clé LiteLLM ↔ plan (best-effort, jamais bloquant)
        litellm_note = ""
        try:
            sync_fn = self._litellm_sync
            if sync_fn is None:
                from axora.llm.litellm_sync import sync_tenant_litellm as sync_fn
            sync = await sync_fn(target.id, plan, email=target.email)
            litellm_note = f" | litellm: {sync['action']} ({sync['detail']})"
        except Exception:  # noqa: BLE001
            logger.warning("sync LiteLLM échouée pour %s", target.id, exc_info=True)
            litellm_note = " | litellm: erreur (voir logs)"
        await self._auth_service.audit(admin, "account.plan", "account", target.id, f"plan={plan}{litellm_note}")
        return {"account_id": target.id, "email": target.email, "plan": plan}

    async def set_disabled(self, admin: Account, account_ref: str, disabled: bool) -> dict[str, Any]:
        target = await self.find_account(account_ref)
        if disabled and target.id == admin.id:
            raise AdminError("Impossible de désactiver son propre compte.")
        await self._auth_service.set_disabled(target.id, disabled)
        action = "account.disable" if disabled else "account.enable"
        await self._auth_service.audit(admin, action, "account", target.id, target.email)
        return {"account_id": target.id, "email": target.email, "active": not disabled}

    async def set_role(self, admin: Account, account_ref: str, role: str) -> dict[str, Any]:
        if role not in ("client", "admin"):
            raise AdminError("Rôle invalide : client|admin.")
        target = await self.find_account(account_ref)
        if target.id == admin.id and role != "admin":
            raise AdminError("Impossible de retirer votre propre rôle admin.")
        await self._auth_service.set_role(target.id, role)
        await self._auth_service.audit(admin, f"account.role.{role}", "account", target.id, target.email)
        return {"account_id": target.id, "email": target.email, "role": role}

    async def audit_history(self, limit: int = 100) -> list[dict[str, Any]]:
        return await self._auth_service.audit_history(limit=limit)

    # ---------- Credentials LLM (par tenant/plan) ----------

    @property
    def _creds(self):
        if self._llm_creds is not None:
            return self._llm_creds
        from axora.llm.credentials import credential_resolver
        return credential_resolver

    async def llm_credentials_list(self, scope: str | None = None) -> list[dict[str, Any]]:
        return await self._creds.list(scope=scope)

    async def llm_credential_set(
        self,
        admin: Account,
        scope: str,
        scope_key: str,
        provider: str,
        api_key: str | None = None,
        base_url: str | None = None,
        model: str | None = None,
    ) -> dict[str, Any]:
        try:
            await self._creds.set(
                scope, scope_key, provider,
                api_key=api_key, base_url=base_url, model=model,
            )
        except ValueError as exc:
            raise AdminError(str(exc))
        await self._auth_service.audit(
            admin, "llm_credential.set", "llm_credential",
            f"{scope}:{scope_key}:{provider}",
            f"model={model or '-'} base_url={base_url or '-'} key={'oui' if api_key else 'inchangée'}",
        )
        return {"scope": scope, "scope_key": scope_key, "provider": provider}

    async def llm_credential_delete(
        self, admin: Account, scope: str, scope_key: str, provider: str
    ) -> dict[str, Any]:
        deleted = await self._creds.delete(scope, scope_key, provider)
        if deleted:
            await self._auth_service.audit(
                admin, "llm_credential.delete", "llm_credential",
                f"{scope}:{scope_key}:{provider}",
            )
        return {"deleted": deleted}

    # ---------- Limites par plan (quotas backoffice) ----------

    async def plan_limits_effective(self) -> list[dict[str, Any]]:
        """Overrides DB + fallback JSON effectif pour information."""
        overrides = await self._billing_service.list_plan_limits()
        return overrides

    async def plan_limit_set(
        self, admin: Account, plan: str, metric: str, value: int
    ) -> dict[str, Any]:
        try:
            result = await self._billing_service.set_plan_limit(
                plan, metric, value, actor_id=admin.id
            )
        except ValueError as exc:
            raise AdminError(str(exc))
        await self._auth_service.audit(
            admin, "plan_limit.set", "plan_limit",
            f"{result['plan']}:{result['metric']}", f"value={result['value']}",
        )
        return result

    async def plan_limit_delete(self, admin: Account, plan: str, metric: str) -> dict[str, Any]:
        deleted = await self._billing_service.delete_plan_limit(plan, metric)
        if deleted:
            await self._auth_service.audit(
                admin, "plan_limit.delete", "plan_limit", f"{plan}:{metric}",
            )
        return {"deleted": deleted}


admin_service = AdminService()

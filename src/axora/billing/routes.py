"""Account & admin HTTP endpoints (AX-12 P1).

`/account/*` : solde, abonnement, usage — côté client.
`/admin/*` : gestion des comptes et recharges manuelles — role=admin.
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from axora.auth.deps import auth_service, current_account, require_admin
from axora.auth.service import Account, accounts_table
from axora.billing.service import billing_service
from axora.orgs.models import organizations_table, organization_members_table, projects_table
from axora.payments.models import payments_table
from axora.platform.control_db import ControlSessionLocal

logger = logging.getLogger("axora.billing.routes")

router = APIRouter(tags=["Account & Billing"])


class AccountSummary(BaseModel):
    account: dict[str, Any]
    balance: int
    subscription: dict[str, Any] | None


class CreditTopupRequest(BaseModel):
    amount: int = Field(gt=0, le=10_000_000)
    reason: str = Field(default="topup", max_length=30)
    ref_id: str | None = Field(default=None, max_length=100)


class PlanUpdateRequest(BaseModel):
    plan: str = Field(pattern="^(trial|standard|pro)$")


class RoleUpdateRequest(BaseModel):
    role: str = Field(pattern="^(client|admin)$")


@router.get("/account/summary", response_model=AccountSummary)
async def account_summary(account: Account = Depends(current_account)) -> AccountSummary:
    await billing_service.ensure_trial(account.id)
    return AccountSummary(
        account={
            "id": account.id,
            "email": account.email,
            "display_name": account.display_name,
            "role": account.role,
        },
        balance=await billing_service.balance(account.id),
        subscription=await billing_service.subscription(account.id),
    )


@router.get("/account/usage")
async def account_usage(
    account: Account = Depends(current_account),
    limit: int = Query(default=50, le=200),
    offset: int = Query(default=0, ge=0),
) -> dict[str, Any]:
    return {
        "events": await billing_service.usage_history(account.id, limit=limit, offset=offset),
        "ledger": await billing_service.ledger_history(account.id, limit=limit, offset=offset),
    }


# ---------- Admin ----------

async def _account_or_404(account_id: str) -> Account:
    target = await auth_service.get_account(account_id)
    if target is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Compte introuvable.")
    return target


@router.get("/admin/stats")
async def admin_stats(admin: Account = Depends(require_admin)) -> dict[str, Any]:
    """Vue d'ensemble plateforme : comptes, abonnements, paiements, usage."""
    async with ControlSessionLocal() as session:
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
    accounts = await auth_service.list_accounts()
    plans: dict[str, int] = {}
    balances_total = 0
    for acc in accounts:
        sub = await billing_service.subscription(acc.id)
        plan = (sub or {}).get("plan", "trial")
        plans[plan] = plans.get(plan, 0) + 1
        balances_total += await billing_service.balance(acc.id)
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


@router.get("/admin/accounts")
async def admin_list_accounts(admin: Account = Depends(require_admin)) -> dict[str, Any]:
    accounts = await auth_service.list_accounts()
    out = []
    for acc in accounts:
        out.append(
            {
                "id": acc.id,
                "email": acc.email,
                "display_name": acc.display_name,
                "role": acc.role,
                "active": acc.is_active,
                "balance": await billing_service.balance(acc.id),
                "subscription": await billing_service.subscription(acc.id),
                "created_at": acc.created_at.isoformat() if acc.created_at else None,
                "disabled_at": acc.disabled_at.isoformat() if acc.disabled_at else None,
            }
        )
    return {"accounts": out}


@router.get("/admin/accounts/{account_id}")
async def admin_account_detail(account_id: str, admin: Account = Depends(require_admin)) -> dict[str, Any]:
    """Fiche 360° : compte + abo + usage + orgs/projets + paiements."""
    target = await _account_or_404(account_id)
    async with ControlSessionLocal() as session:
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
                "status": p["status"], "created_at": p["created_at"].isoformat() if p["created_at"] else None,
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
    usage = await billing_service.usage_history(account_id, limit=20)
    ledger = await billing_service.ledger_history(account_id, limit=20)
    return {
        "account": {
            "id": target.id, "email": target.email, "display_name": target.display_name,
            "role": target.role, "active": target.is_active,
            "created_at": target.created_at.isoformat() if target.created_at else None,
            "disabled_at": target.disabled_at.isoformat() if target.disabled_at else None,
        },
        "balance": await billing_service.balance(account_id),
        "subscription": await billing_service.subscription(account_id),
        "usage_events": usage,
        "ledger": ledger,
        "organizations": [dict(o) for o in orgs],
        "memberships": [dict(m) for m in member_rows],
        "projects": projects,
        "payments": payments,
    }


@router.post("/admin/accounts/{account_id}/disable")
async def admin_disable_account(account_id: str, admin: Account = Depends(require_admin)) -> dict[str, Any]:
    target = await _account_or_404(account_id)
    if target.id == admin.id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Impossible de désactiver son propre compte.")
    await auth_service.set_disabled(account_id, True)
    await auth_service.audit(admin, "account.disable", "account", account_id, target.email)
    logger.info("Admin %s a désactivé le compte %s", admin.email, account_id)
    return {"account_id": account_id, "active": False}


@router.post("/admin/accounts/{account_id}/enable")
async def admin_enable_account(account_id: str, admin: Account = Depends(require_admin)) -> dict[str, Any]:
    target = await _account_or_404(account_id)
    await auth_service.set_disabled(account_id, False)
    await auth_service.audit(admin, "account.enable", "account", account_id, target.email)
    return {"account_id": account_id, "active": True}


@router.post("/admin/accounts/{account_id}/role")
async def admin_set_role(
    account_id: str,
    payload: RoleUpdateRequest,
    admin: Account = Depends(require_admin),
) -> dict[str, Any]:
    target = await _account_or_404(account_id)
    if target.id == admin.id and payload.role != "admin":
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Impossible de retirer votre propre rôle admin.")
    await auth_service.set_role(account_id, payload.role)
    await auth_service.audit(admin, f"account.role.{payload.role}", "account", account_id, target.email)
    return {"account_id": account_id, "role": payload.role}


@router.get("/admin/payments")
async def admin_list_payments(
    admin: Account = Depends(require_admin),
    status_filter: str | None = Query(default=None, alias="status"),
    limit: int = Query(default=100, le=500),
) -> dict[str, Any]:
    async with ControlSessionLocal() as session:
        q = select(payments_table).order_by(payments_table.c.created_at.desc()).limit(limit)
        if status_filter:
            q = q.where(payments_table.c.status == status_filter)
        rows = (await session.execute(q)).mappings().all()
    return {
        "payments": [
            {
                "id": p["id"], "account_id": p["account_id"], "provider": p["provider"],
                "pack_id": p["pack_id"], "credits": p["credits"], "amount": p["amount"],
                "currency": p["currency"], "status": p["status"],
                "created_at": p["created_at"].isoformat() if p["created_at"] else None,
                "paid_at": p["paid_at"].isoformat() if p["paid_at"] else None,
            }
            for p in rows
        ]
    }


@router.get("/admin/orgs")
async def admin_list_orgs(admin: Account = Depends(require_admin)) -> dict[str, Any]:
    async with ControlSessionLocal() as session:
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
    return {
        "orgs": [
            {
                "id": o["id"], "name": o["name"], "owner_account_id": o["owner_account_id"],
                "created_at": o["created_at"].isoformat() if o["created_at"] else None,
                "members": by_org.get(o["id"], {}).get("members", 0),
                "projects": by_org.get(o["id"], {}).get("projects", 0),
            }
            for o in orgs
        ]
    }


@router.get("/admin/audit")
async def admin_audit_log(
    admin: Account = Depends(require_admin),
    limit: int = Query(default=100, le=500),
) -> dict[str, Any]:
    return {"entries": await auth_service.audit_history(limit=limit)}


@router.post("/admin/accounts/{account_id}/credits")
async def admin_topup(
    account_id: str,
    payload: CreditTopupRequest,
    admin: Account = Depends(require_admin),
) -> dict[str, Any]:
    target = await _account_or_404(account_id)
    new_balance = await billing_service.credit(
        account_id, payload.amount, reason=payload.reason, ref_id=payload.ref_id
    )
    await auth_service.audit(
        admin, "account.topup", "account", account_id,
        f"+{payload.amount} cr (reason={payload.reason}) → solde {new_balance}",
    )
    logger.info("Admin %s a crédité %s de %d crédits (solde=%d)", admin.email, account_id, payload.amount, new_balance)
    return {"account_id": account_id, "balance": new_balance}


@router.post("/admin/accounts/{account_id}/plan")
async def admin_set_plan(
    account_id: str,
    payload: PlanUpdateRequest,
    admin: Account = Depends(require_admin),
) -> dict[str, Any]:
    target = await _account_or_404(account_id)
    await billing_service.set_plan(account_id, payload.plan)
    await auth_service.audit(admin, "account.plan", "account", account_id, f"plan={payload.plan}")
    return {"account_id": account_id, "plan": payload.plan}

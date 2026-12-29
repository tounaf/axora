"""Account & admin HTTP endpoints (AX-12 P1).

`/account/*` : solde, abonnement, usage — côté client.
`/admin/*` : gestion des comptes et recharges manuelles — role=admin.
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field

from axora.auth.deps import auth_service, current_account, require_admin
from axora.auth.service import Account
from axora.billing.service import billing_service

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
                "balance": await billing_service.balance(acc.id),
                "subscription": await billing_service.subscription(acc.id),
                "created_at": acc.created_at.isoformat() if acc.created_at else None,
            }
        )
    return {"accounts": out}


@router.post("/admin/accounts/{account_id}/credits")
async def admin_topup(
    account_id: str,
    payload: CreditTopupRequest,
    admin: Account = Depends(require_admin),
) -> dict[str, Any]:
    target = await auth_service.get_account(account_id)
    if target is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Compte introuvable.")
    new_balance = await billing_service.credit(
        account_id, payload.amount, reason=payload.reason, ref_id=payload.ref_id
    )
    logger.info("Admin %s a crédité %s de %d crédits (solde=%d)", admin.email, account_id, payload.amount, new_balance)
    return {"account_id": account_id, "balance": new_balance}


@router.post("/admin/accounts/{account_id}/plan")
async def admin_set_plan(
    account_id: str,
    payload: PlanUpdateRequest,
    admin: Account = Depends(require_admin),
) -> dict[str, Any]:
    target = await auth_service.get_account(account_id)
    if target is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Compte introuvable.")
    await billing_service.set_plan(account_id, payload.plan)
    return {"account_id": account_id, "plan": payload.plan}

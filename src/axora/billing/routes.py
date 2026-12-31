"""Account & admin HTTP endpoints (AX-12 P1, backoffice AX-22).

`/account/*` : solde, abonnement, usage — côté client.
`/admin/*` : gestion des comptes — role=admin. Toute la logique vit dans
`axora.admin.service.AdminService`, partagée avec les outils chat.
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field

from axora.admin.service import AdminError, admin_service
from axora.auth.deps import current_account, require_admin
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


class RoleUpdateRequest(BaseModel):
    role: str = Field(pattern="^(client|admin)$")


class LlmCredentialRequest(BaseModel):
    scope: str = Field(pattern="^(tenant|plan)$")
    scope_key: str = Field(min_length=1, max_length=64)
    provider: str = Field(min_length=1, max_length=40)
    api_key: str | None = Field(default=None, max_length=500)
    base_url: str | None = Field(default=None, max_length=300)
    model: str | None = Field(default=None, max_length=120)


class PlanLimitRequest(BaseModel):
    plan: str = Field(min_length=1, max_length=30)
    metric: str = Field(min_length=1, max_length=40)
    value: int = Field(ge=-1, description="-1 = illimité")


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

def _admin_error(exc: AdminError) -> HTTPException:
    code = status.HTTP_404_NOT_FOUND if "introuvable" in str(exc).lower() else status.HTTP_400_BAD_REQUEST
    return HTTPException(status_code=code, detail=str(exc))


@router.get("/admin/stats")
async def admin_stats(admin: Account = Depends(require_admin)) -> dict[str, Any]:
    return await admin_service.stats()


@router.get("/admin/accounts")
async def admin_list_accounts(
    admin: Account = Depends(require_admin),
    q: str | None = Query(default=None),
) -> dict[str, Any]:
    return {"accounts": await admin_service.list_accounts(query=q)}


@router.get("/admin/accounts/{account_id}")
async def admin_account_detail(account_id: str, admin: Account = Depends(require_admin)) -> dict[str, Any]:
    try:
        return await admin_service.account_detail(account_id)
    except AdminError as exc:
        raise _admin_error(exc)


@router.post("/admin/accounts/{account_id}/disable")
async def admin_disable_account(account_id: str, admin: Account = Depends(require_admin)) -> dict[str, Any]:
    try:
        target = await admin_service.find_account(account_id)
        return await admin_service.set_disabled(admin, target.id, True)
    except AdminError as exc:
        raise _admin_error(exc)


@router.post("/admin/accounts/{account_id}/enable")
async def admin_enable_account(account_id: str, admin: Account = Depends(require_admin)) -> dict[str, Any]:
    try:
        target = await admin_service.find_account(account_id)
        return await admin_service.set_disabled(admin, target.id, False)
    except AdminError as exc:
        raise _admin_error(exc)


@router.post("/admin/accounts/{account_id}/role")
async def admin_set_role(
    account_id: str,
    payload: RoleUpdateRequest,
    admin: Account = Depends(require_admin),
) -> dict[str, Any]:
    try:
        return await admin_service.set_role(admin, account_id, payload.role)
    except AdminError as exc:
        raise _admin_error(exc)


@router.get("/admin/payments")
async def admin_list_payments(
    admin: Account = Depends(require_admin),
    status_filter: str | None = Query(default=None, alias="status"),
    limit: int = Query(default=100, le=500),
) -> dict[str, Any]:
    return {"payments": await admin_service.payments(status_filter=status_filter, limit=limit)}


@router.get("/admin/orgs")
async def admin_list_orgs(admin: Account = Depends(require_admin)) -> dict[str, Any]:
    return {"orgs": await admin_service.orgs()}


@router.get("/admin/audit")
async def admin_audit_log(
    admin: Account = Depends(require_admin),
    limit: int = Query(default=100, le=500),
) -> dict[str, Any]:
    return {"entries": await admin_service.audit_history(limit=limit)}


@router.post("/admin/accounts/{account_id}/credits")
async def admin_topup(
    account_id: str,
    payload: CreditTopupRequest,
    admin: Account = Depends(require_admin),
) -> dict[str, Any]:
    try:
        return await admin_service.topup(
            admin, account_id, payload.amount, reason=payload.reason, ref_id=payload.ref_id
        )
    except AdminError as exc:
        raise _admin_error(exc)


@router.post("/admin/accounts/{account_id}/plan")
async def admin_set_plan(
    account_id: str,
    payload: PlanUpdateRequest,
    admin: Account = Depends(require_admin),
) -> dict[str, Any]:
    try:
        return await admin_service.set_plan(admin, account_id, payload.plan)
    except AdminError as exc:
        raise _admin_error(exc)


# ---------- Admin : credentials LLM (par tenant/plan) ----------

@router.get("/admin/llm-credentials")
async def admin_llm_credentials(
    admin: Account = Depends(require_admin),
    scope: str | None = Query(default=None),
) -> dict[str, Any]:
    return {"credentials": await admin_service.llm_credentials_list(scope=scope)}


@router.put("/admin/llm-credentials")
async def admin_llm_credential_set(
    payload: LlmCredentialRequest,
    admin: Account = Depends(require_admin),
) -> dict[str, Any]:
    try:
        return await admin_service.llm_credential_set(
            admin, payload.scope, payload.scope_key, payload.provider,
            api_key=payload.api_key, base_url=payload.base_url, model=payload.model,
        )
    except AdminError as exc:
        raise _admin_error(exc)


@router.delete("/admin/llm-credentials/{scope}/{scope_key}/{provider}")
async def admin_llm_credential_delete(
    scope: str,
    scope_key: str,
    provider: str,
    admin: Account = Depends(require_admin),
) -> dict[str, Any]:
    return await admin_service.llm_credential_delete(admin, scope, scope_key, provider)


# ---------- Admin : limites par plan (quotas) ----------

@router.get("/admin/plan-limits")
async def admin_plan_limits(admin: Account = Depends(require_admin)) -> dict[str, Any]:
    """Overrides backoffice (table plan_limits) — les quotas effectifs
    tombent sur PLAN_LIMITS_JSON quand aucune ligne n'existe."""
    return {"limits": await admin_service.plan_limits_effective()}


@router.put("/admin/plan-limits")
async def admin_plan_limit_set(
    payload: PlanLimitRequest,
    admin: Account = Depends(require_admin),
) -> dict[str, Any]:
    try:
        return await admin_service.plan_limit_set(
            admin, payload.plan, payload.metric, payload.value
        )
    except AdminError as exc:
        raise _admin_error(exc)


@router.delete("/admin/plan-limits/{plan}/{metric}")
async def admin_plan_limit_delete(
    plan: str,
    metric: str,
    admin: Account = Depends(require_admin),
) -> dict[str, Any]:
    return await admin_service.plan_limit_delete(admin, plan, metric)

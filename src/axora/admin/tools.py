"""Outils chat du backoffice Axora — réservés aux platform admins.

Le backoffice est piloté par le chat : un admin demande « crédite 500
crédits à X », « désactive ce compte », « stats du mois » et l'agent
exécute via ces outils. Chaque execute() revérifie que l'appelant
(ContextVar `caller_account_id`, posé par la couche API) est bien
role=admin — un non-admin qui devine le nom de l'outil reçoit une
erreur, jamais une action.
"""

from __future__ import annotations

import logging
from typing import Any

from axora.admin.service import AdminError, admin_service
from axora.auth.deps import auth_service
from axora.orgs.tools import caller_account_id
from axora.tools.interface import ToolResult

logger = logging.getLogger("axora.admin.tools")


async def _admin_caller() -> Any:
    """Retourne le Account admin de l'appelant, ou None."""
    account_id = caller_account_id.get()
    if account_id is None:
        return None
    account = await auth_service.get_account(account_id)
    if account is None or not account.is_admin or not account.is_active:
        return None
    return account


def _denied() -> ToolResult:
    return ToolResult(
        status="error",
        error_code="FORBIDDEN",
        message="Ces outils sont réservés aux administrateurs de la plateforme Axora.",
    )


def _err(exc: Exception) -> ToolResult:
    return ToolResult(status="error", error_code="ADMIN_ERROR", message=str(exc))


class _AdminTool:
    service = admin_service

    async def _caller(self) -> Any:
        return await _admin_caller()


class AdminStatsTool(_AdminTool):
    """Vue d'ensemble plateforme : comptes, abonnements, paiements, usage."""

    @property
    def name(self) -> str:
        return "admin_stats"

    @property
    def description(self) -> str:
        return (
            "Platform admin only. Get Axora platform overview: total/admin/disabled "
            "accounts, plan distribution, credits in circulation, orgs/projects/members "
            "counts, and payment totals (paid count+amount, pending). Use for questions "
            "like 'how many subscribers', 'revenue', 'platform health'."
        )

    @property
    def parameters_schema(self) -> dict[str, Any]:
        return {"type": "object", "properties": {}, "required": []}

    async def execute(self, arguments: dict[str, Any]) -> ToolResult:
        if await self._caller() is None:
            return _denied()
        try:
            return ToolResult(status="success", data=await self.service.stats())
        except Exception as exc:  # noqa: BLE001
            logger.warning("admin_stats failed: %s", exc)
            return _err(exc)


class AdminAccountsTool(_AdminTool):
    """Lister les comptes ou voir la fiche détaillée d'un compte."""

    @property
    def name(self) -> str:
        return "admin_accounts"

    @property
    def description(self) -> str:
        return (
            "Platform admin only. List subscriber accounts (optional text filter on "
            "email/name) OR pass `account` (email or id) for a full detail: balance, "
            "subscription, recent usage, credit ledger, orgs, projects, payments."
        )

    @property
    def parameters_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Filter on email or display name (list mode)."},
                "account": {"type": "string", "description": "Account email or id for detail mode."},
            },
            "required": [],
        }

    async def execute(self, arguments: dict[str, Any]) -> ToolResult:
        admin = await self._caller()
        if admin is None:
            return _denied()
        try:
            account_ref = (arguments.get("account") or "").strip()
            if account_ref:
                target = await self.service.find_account(account_ref)
                return ToolResult(status="success", data=await self.service.account_detail(target.id))
            accounts = await self.service.list_accounts(query=arguments.get("query"))
            return ToolResult(status="success", data={"accounts": accounts, "count": len(accounts)})
        except AdminError as exc:
            return _err(exc)
        except Exception as exc:  # noqa: BLE001
            logger.warning("admin_accounts failed: %s", exc)
            return _err(exc)


class AdminAccountActionTool(_AdminTool):
    """Actions d'administration sur un compte — toutes auditées."""

    @property
    def name(self) -> str:
        return "admin_account_action"

    @property
    def description(self) -> str:
        return (
            "Platform admin only. Manage a subscriber account. Actions: "
            "'topup' (grant credits, needs amount), 'set_plan' (trial|standard|pro), "
            "'disable'/'enable' (block/unblock account), 'set_role' (client|admin). "
            "Target account by email or id. ALWAYS confirm the target and action with "
            "the user before executing a write action. Every action is audit-logged."
        )

    @property
    def parameters_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["topup", "set_plan", "disable", "enable", "set_role"]},
                "account": {"type": "string", "description": "Target account email or id."},
                "amount": {"type": "integer", "description": "Credits to grant (topup only)."},
                "plan": {"type": "string", "enum": ["trial", "standard", "pro"], "description": "set_plan only."},
                "role": {"type": "string", "enum": ["client", "admin"], "description": "set_role only."},
                "reason": {"type": "string", "description": "Reason for topup (audit)."},
            },
            "required": ["action", "account"],
        }

    async def execute(self, arguments: dict[str, Any]) -> ToolResult:
        admin = await self._caller()
        if admin is None:
            return _denied()
        action = (arguments.get("action") or "").strip()
        account_ref = (arguments.get("account") or "").strip()
        if not action or not account_ref:
            return ToolResult(status="error", error_code="BAD_ARGS", message="action et account requis.")
        try:
            if action == "topup":
                amount = int(arguments.get("amount") or 0)
                if amount <= 0:
                    return ToolResult(status="error", error_code="BAD_ARGS", message="amount doit être > 0.")
                data = await self.service.topup(
                    admin, account_ref, amount,
                    reason=arguments.get("reason") or "topup",
                )
            elif action == "set_plan":
                plan = (arguments.get("plan") or "").strip()
                data = await self.service.set_plan(admin, account_ref, plan)
            elif action == "disable":
                data = await self.service.set_disabled(admin, account_ref, True)
            elif action == "enable":
                data = await self.service.set_disabled(admin, account_ref, False)
            elif action == "set_role":
                data = await self.service.set_role(admin, account_ref, (arguments.get("role") or "").strip())
            else:
                return ToolResult(status="error", error_code="BAD_ARGS", message=f"Action inconnue : {action}")
            logger.info("Admin %s a exécuté %s sur %s", admin.email, action, account_ref)
            return ToolResult(status="success", data=data)
        except AdminError as exc:
            return _err(exc)
        except Exception as exc:  # noqa: BLE001
            logger.warning("admin_account_action failed: %s", exc)
            return _err(exc)


class AdminPaymentsTool(_AdminTool):
    """Historique des paiements plateforme (tous comptes)."""

    @property
    def name(self) -> str:
        return "admin_payments"

    @property
    def description(self) -> str:
        return (
            "Platform admin only. List platform payments across all accounts, "
            "optionally filtered by status (pending|paid|failed|expired)."
        )

    @property
    def parameters_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "status": {"type": "string", "description": "Filter: pending|paid|failed|expired."},
                "limit": {"type": "integer", "description": "Max rows (default 50)."},
            },
            "required": [],
        }

    async def execute(self, arguments: dict[str, Any]) -> ToolResult:
        if await self._caller() is None:
            return _denied()
        try:
            payments = await self.service.payments(
                status_filter=arguments.get("status"),
                limit=min(int(arguments.get("limit") or 50), 200),
            )
            return ToolResult(status="success", data={"payments": payments, "count": len(payments)})
        except Exception as exc:  # noqa: BLE001
            logger.warning("admin_payments failed: %s", exc)
            return _err(exc)


class AdminOrgsTool(_AdminTool):
    """Liste des organisations et leurs projets/membres."""

    @property
    def name(self) -> str:
        return "admin_orgs"

    @property
    def description(self) -> str:
        return (
            "Platform admin only. List all organizations on the platform with "
            "member and project counts."
        )

    @property
    def parameters_schema(self) -> dict[str, Any]:
        return {"type": "object", "properties": {}, "required": []}

    async def execute(self, arguments: dict[str, Any]) -> ToolResult:
        if await self._caller() is None:
            return _denied()
        try:
            orgs = await self.service.orgs()
            return ToolResult(status="success", data={"orgs": orgs, "count": len(orgs)})
        except Exception as exc:  # noqa: BLE001
            logger.warning("admin_orgs failed: %s", exc)
            return _err(exc)


class AdminAuditTool(_AdminTool):
    """Journal des actions d'administration."""

    @property
    def name(self) -> str:
        return "admin_audit"

    @property
    def description(self) -> str:
        return (
            "Platform admin only. Show the admin audit log: who did what "
            "(credits, plan changes, disable/enable, role changes) and when."
        )

    @property
    def parameters_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {"limit": {"type": "integer", "description": "Max entries (default 50)."}},
            "required": [],
        }

    async def execute(self, arguments: dict[str, Any]) -> ToolResult:
        if await self._caller() is None:
            return _denied()
        try:
            entries = await self.service.audit_history(limit=min(int(arguments.get("limit") or 50), 200))
            return ToolResult(status="success", data={"entries": entries, "count": len(entries)})
        except Exception as exc:  # noqa: BLE001
            logger.warning("admin_audit failed: %s", exc)
            return _err(exc)


ADMIN_TOOLS = [
    AdminStatsTool(),
    AdminAccountsTool(),
    AdminAccountActionTool(),
    AdminPaymentsTool(),
    AdminOrgsTool(),
    AdminAuditTool(),
]

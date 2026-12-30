"""Control-plane agent tools (AX-14 O2) — org/workspace/member management.

These tools are registered on tenant runtimes in SaaS mode only. They act
ON BEHALF OF the account that sent the chat message: the caller id travels
in a ContextVar set per request, so a runtime shared by several members of
the same project+role stays correct for everyone.

Permission enforcement lives in OrgService — the tools only translate
arguments and map OrgError/ProjectAccessDenied to ToolResult errors.
"""

from __future__ import annotations

import logging
from contextvars import ContextVar
from typing import Any

from axora.orgs.service import OrgError, ProjectAccessDenied, org_service
from axora.tools.interface import ToolResult

logger = logging.getLogger("axora.orgs.tools")

#: Account id of the user currently chatting — set by the API layer per
#: request, read by every control-plane tool at execute() time.
caller_account_id: ContextVar[str | None] = ContextVar("axora_caller_account", default=None)


def _caller() -> str | None:
    return caller_account_id.get()


def _err(exc: Exception) -> ToolResult:
    return ToolResult(status="error", error_code="ORG_ERROR", message=str(exc))


class OrgOverviewTool:
    """Read the caller's organization: name, role, projects and roles."""

    def __init__(self, service=None) -> None:
        self._service = service or org_service

    @property
    def name(self) -> str:
        return "org_overview"

    @property
    def description(self) -> str:
        return (
            "Get the user's organization overview: org name, the user's org role, "
            "and the list of workspaces (projects) they can access with their role "
            "on each (viewer/editor/admin). Use before project_manage or "
            "member_manage to know what exists."
        )

    @property
    def parameters_schema(self) -> dict[str, Any]:
        return {"type": "object", "properties": {}, "required": []}

    async def execute(self, arguments: dict[str, Any]) -> ToolResult:
        account_id = _caller()
        if account_id is None:
            return ToolResult(status="error", error_code="NO_CALLER",
                              message="No authenticated caller.")
        try:
            data = await self._service.org_overview(account_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("org_overview failed: %s", exc)
            return _err(exc)
        return ToolResult(status="success", data=data)


class ProjectManageTool:
    """Create, rename or archive workspaces (projects) — owner/admin only."""

    def __init__(self, service=None) -> None:
        self._service = service or org_service

    @property
    def name(self) -> str:
        return "project_manage"

    @property
    def description(self) -> str:
        return (
            "Manage the organization's workspaces (projects): 'create' a new "
            "isolated workspace (e.g. CRM, ERP), 'rename' or 'archive' an "
            "existing one. Each workspace has its own data and conversation "
            "history. Only org owners/admins can use this. After creating a "
            "workspace, tell the user to switch to it (workspace selector)."
        )

    @property
    def parameters_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["create", "rename", "archive"],
                    "description": "The management action to perform.",
                },
                "name": {
                    "type": "string",
                    "description": "Workspace name — required for 'create', new name for 'rename'.",
                },
                "project": {
                    "type": "string",
                    "description": "Target workspace: its name or id (from org_overview). Required for 'rename'/'archive'.",
                },
            },
            "required": ["action"],
        }

    async def execute(self, arguments: dict[str, Any]) -> ToolResult:
        account_id = _caller()
        if account_id is None:
            return ToolResult(status="error", error_code="NO_CALLER",
                              message="No authenticated caller.")
        action = (arguments.get("action") or "").strip().lower()
        try:
            if action == "create":
                project = await self._service.create_project(account_id, arguments.get("name") or "")
                return ToolResult(
                    status="success",
                    data={"id": project.id, "name": project.name, "slug": project.slug},
                    message=f"Espace « {project.name} » créé.",
                )
            project = await self._service.find_project(account_id, arguments.get("project") or "")
            if action == "rename":
                updated = await self._service.rename_project(
                    account_id, project.id, arguments.get("name") or "")
                return ToolResult(
                    status="success",
                    data={"id": updated.id, "name": updated.name},
                    message=f"Espace renommé « {updated.name} ».",
                )
            if action == "archive":
                await self._service.archive_project(account_id, project.id)
                return ToolResult(
                    status="success",
                    data={"id": project.id, "name": project.name, "status": "archived"},
                    message=f"Espace « {project.name} » archivé.",
                )
            return ToolResult(status="error", error_code="BAD_ACTION",
                              message=f"Action inconnue '{action}' — create|rename|archive.")
        except (OrgError, ProjectAccessDenied) as exc:
            return _err(exc)
        except Exception as exc:  # noqa: BLE001
            logger.warning("project_manage failed: %s", exc)
            return _err(exc)


class MemberManageTool:
    """Manage org members and their per-project roles."""

    def __init__(self, service=None) -> None:
        self._service = service or org_service

    @property
    def name(self) -> str:
        return "member_manage"

    @property
    def description(self) -> str:
        return (
            "Manage the organization's members: 'list' members and their "
            "project roles, 'add' a member by email (optionally scoped to a "
            "workspace with role viewer/editor/admin — unknown emails get an "
            "invite), 'set_role' to change someone's role on a workspace, "
            "'remove' a member from a workspace or the org. Roles: viewer = "
            "read-only, editor = read+write, admin = manage the workspace."
        )

    @property
    def parameters_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["list", "add", "set_role", "remove"],
                    "description": "The member management action.",
                },
                "email": {
                    "type": "string",
                    "description": "Member email — required for 'add'.",
                },
                "member": {
                    "type": "string",
                    "description": "Member email or account id — for 'set_role'/'remove'.",
                },
                "project": {
                    "type": "string",
                    "description": "Workspace name or id to scope the action (from org_overview).",
                },
                "role": {
                    "type": "string",
                    "enum": ["viewer", "editor", "admin"],
                    "description": "Project role — for 'add'/'set_role'.",
                },
            },
            "required": ["action"],
        }

    async def execute(self, arguments: dict[str, Any]) -> ToolResult:
        account_id = _caller()
        if account_id is None:
            return ToolResult(status="error", error_code="NO_CALLER",
                              message="No authenticated caller.")
        action = (arguments.get("action") or "").strip().lower()
        try:
            if action == "list":
                return ToolResult(status="success", data=await self._service.list_members(account_id))

            project_ref = arguments.get("project")
            project_id = None
            if project_ref:
                project = await self._service.find_project(account_id, project_ref)
                project_id = project.id

            if action == "add":
                res = await self._service.add_member(
                    account_id, arguments.get("email") or "",
                    project_id=project_id, project_role=arguments.get("role") or "editor",
                )
                return ToolResult(status="success", data=res,
                                  message=f"Membre traité: {res.get('status')} ({res.get('email')}).")

            member_ref = arguments.get("member") or arguments.get("email") or ""
            member_id = await self._service.find_member(account_id, member_ref)
            if action == "set_role":
                res = await self._service.set_project_role(
                    account_id, project_id or "", member_id, arguments.get("role") or "")
                return ToolResult(status="success", data=res,
                                  message=f"Rôle mis à jour: {res['role']} sur l'espace.")
            if action == "remove":
                res = await self._service.remove_member(
                    account_id, member_id, project_id=project_id)
                return ToolResult(status="success", data=res,
                                  message="Membre retiré.")
            return ToolResult(status="error", error_code="BAD_ACTION",
                              message=f"Action inconnue '{action}' — list|add|set_role|remove.")
        except (OrgError, ProjectAccessDenied) as exc:
            return _err(exc)
        except Exception as exc:  # noqa: BLE001
            logger.warning("member_manage failed: %s", exc)
            return _err(exc)

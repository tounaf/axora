"""Per-tenant runtime: everything the agent needs for ONE account.

Bundles the tenant's engine/session factory, semantic service, isolated
DynamicSchema, observation store, tool registry, view registry and agent
runtime — so two accounts can never share state.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from axora.agent.runtime import AgentRuntime
from axora.auth.service import Account
from axora.config import settings
from axora.conversations.store import SqlConversationStore, ensure_axora_tables
from axora.files.models import ensure_files_tables
from axora.files.service import FileService, build_file_store
from axora.data.dynamic_models import DynamicSchema
from axora.llm.router import get_llm_adapter_routed
from axora.semantic.service import SemanticModelService
from axora.tools.create_record import CreateRecordTool
from axora.tools.design_model import DesignModelTool
from axora.tools.discover_model import DiscoverModelTool
from axora.tools.evolve_schema import EvolveSchemaTool
from axora.tools.install_domain import InstallDomainTool
from axora.tools.installation_status import InstallationStatusTool
from axora.tools.observation_store import ObservationStore
from axora.tools.query_data import QueryDataTool
from axora.tools.render_view import RenderViewTool
from axora.tools.registry import ToolRegistry
from axora.tools.update_record import UpdateRecordTool
from axora.views.builders import (
    DiagramViewBuilder,
    DynamicChartViewBuilder,
    DynamicGridViewBuilder,
    DynamicMetricCardsBuilder,
    DynamicTableViewBuilder,
)
from axora.views.registry import ViewRegistry

logger = logging.getLogger("axora.tenants")

BOOTSTRAP_MANIFEST = """model:
  name: bootstrap_onboarding
  version: "0.0"
  description: >
    Modèle vide — session d'onboarding from scratch en cours.
    L'agent doit interviewer l'utilisateur puis proposer un modèle via design_model.
  entities: {}
"""


@dataclass
class TenantRuntime:
    """Everything bound to one workspace (project in AX-14, account in V1)."""

    account_id: str
    project_id: str | None
    project_role: str | None
    manifest_path: Path
    engine: Any
    session_factory: Any
    semantic_service: SemanticModelService
    schema: DynamicSchema
    observation_store: ObservationStore
    conversation_store: Any
    file_service: Any
    tool_registry: ToolRegistry
    view_registry: ViewRegistry
    agent_runtime: AgentRuntime
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    async def dispose(self) -> None:
        await self.engine.dispose()


class TenantManager:
    """Resolves workspaces (projects) to their isolated runtime.

    AX-14: the cache key is the PROJECT id — one account may hold several
    hot runtimes, one per project it uses. `resolve(account)` is kept for
    the legacy single-workspace path; `resolve_project` is the org path.
    """

    def __init__(self, tenants_root: Path | None = None) -> None:
        self._runtimes: dict[str, TenantRuntime] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self.tenants_root = tenants_root or Path("data/tenants")

    # ---------- provisioning ----------

    def tenant_dir(self, account_id: str) -> Path:
        return self.tenants_root / account_id

    async def provision(self, account: Account, auth_service) -> TenantRuntime:
        """Create the tenant workspace: manifest + business database."""
        tdir = self.tenant_dir(account.id)
        tdir.mkdir(parents=True, exist_ok=True)
        manifest_path = tdir / "manifest.yaml"
        if not manifest_path.exists():
            manifest_path.write_text(BOOTSTRAP_MANIFEST, encoding="utf-8")

        # Default: embedded SQLite per tenant (zero infra). Postgres tenants
        # get their URL injected at provisioning time (install flow).
        db_url = account.tenant_db_url or f"sqlite+aiosqlite:///{tdir}/tenant.db"
        await auth_service.set_tenant(account.id, db_url, str(manifest_path))

        account.tenant_db_url = db_url
        account.manifest_path = str(manifest_path)
        return await self.resolve(account)

    # ---------- resolution ----------

    async def resolve(self, account: Account) -> TenantRuntime:
        """Legacy path: resolve by account id (used when orgs are bypassed)."""
        return await self.resolve_workspace(
            workspace_id=account.id,
            account_id=account.id,
            db_url=account.tenant_db_url or f"sqlite+aiosqlite:///{self.tenant_dir(account.id)}/tenant.db",
            manifest_path=account.manifest_path or str(self.tenant_dir(account.id) / "manifest.yaml"),
            workspace_dir=self.tenant_dir(account.id),
        )

    async def resolve_project(self, project: Any, account_id: str, project_role: str | None = None) -> TenantRuntime:
        """AX-14: resolve a control-plane Project to its isolated runtime.

        Cache key includes the role: a viewer and an editor on the same
        project get DIFFERENT runtimes — the viewer's simply lacks the
        write tools (structural read-only, not a runtime check).
        """
        role_key = project_role or "editor"
        return await self.resolve_workspace(
            workspace_id=f"{project.id}:{role_key}",
            account_id=account_id,
            db_url=project.db_url,
            manifest_path=project.manifest_path,
            workspace_dir=Path(project.dir_path),
            project_id=project.id,
            project_role=project_role,
        )

    async def resolve_workspace(
        self,
        *,
        workspace_id: str,
        account_id: str,
        db_url: str,
        manifest_path: str,
        workspace_dir: Path,
        project_id: str | None = None,
        project_role: str | None = None,
    ) -> TenantRuntime:
        cached = self._runtimes.get(workspace_id)
        if cached is not None:
            return cached

        lock = self._locks.setdefault(workspace_id, asyncio.Lock())
        async with lock:
            cached = self._runtimes.get(workspace_id)
            if cached is not None:
                return cached
            runtime = await self._build_runtime(
                account_id=account_id,
                db_url=db_url,
                manifest_path=manifest_path,
                workspace_dir=workspace_dir,
                project_id=project_id or workspace_id,
                project_role=project_role,
            )
            self._runtimes[workspace_id] = runtime
            return runtime

    async def _build_runtime(
        self,
        *,
        account_id: str,
        db_url: str,
        manifest_path: str,
        workspace_dir: Path,
        project_id: str | None = None,
        project_role: str | None = None,
    ) -> TenantRuntime:
        manifest_path = Path(manifest_path)
        if not manifest_path.is_file():
            manifest_path.parent.mkdir(parents=True, exist_ok=True)
            manifest_path.write_text(BOOTSTRAP_MANIFEST, encoding="utf-8")

        semantic_service = SemanticModelService.from_yaml(manifest_path)
        schema = DynamicSchema()
        schema.build(semantic_service)

        engine = create_async_engine(db_url, echo=False, future=True)
        await ensure_axora_tables(engine)
        await ensure_files_tables(engine)
        session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        observation_store = ObservationStore()
        conversation_store = SqlConversationStore(session_factory)
        file_service = FileService(
            session_factory,
            build_file_store(workspace_dir, project_id=project_id or account_id),
        )

        view_registry = ViewRegistry()
        view_registry.register(DynamicTableViewBuilder(semantic_service))
        view_registry.register(DynamicChartViewBuilder())
        view_registry.register(DynamicMetricCardsBuilder())
        view_registry.register(DynamicGridViewBuilder(semantic_service))
        from axora.views.builders import DynamicCalendarViewBuilder, DynamicKanbanViewBuilder
        view_registry.register(DynamicCalendarViewBuilder(semantic_service))
        view_registry.register(DynamicKanbanViewBuilder(semantic_service))
        view_registry.register(DiagramViewBuilder())

        tool_registry = ToolRegistry()
        tool_registry.register(DiscoverModelTool(semantic_service))
        tool_registry.register(QueryDataTool(semantic_service, session_factory, observation_store=observation_store, schema=schema))
        tool_registry.register(RenderViewTool(view_registry, observation_store))
        read_only = project_role == "viewer"
        if not read_only:
            tool_registry.register(CreateRecordTool(semantic_service, session_factory, schema=schema))
            tool_registry.register(UpdateRecordTool(semantic_service, session_factory, schema=schema))
            from axora.tools.import_records import ImportRecordsTool
            tool_registry.register(ImportRecordsTool(semantic_service, session_factory, schema=schema))
            tool_registry.register(DesignModelTool(workspace_dir=workspace_dir))
            tool_registry.register(EvolveSchemaTool(
                semantic_service, db_engine=engine, schema=schema,
                workspace_dir=workspace_dir, default_manifest_path=manifest_path,
                schema_evolution_enabled=True,
            ))
            tool_registry.register(InstallDomainTool(
                semantic_service, session_factory, db_engine=engine, schema=schema,
                workspace_dir=workspace_dir, canonical_manifest_path=manifest_path,
                default_manifest_path=manifest_path, schema_evolution_enabled=True,
            ))
        tool_registry.register(InstallationStatusTool())
        from axora.files.tools import AttachFileTool, ListAttachmentsTool, ReadFileTool
        tool_registry.register(ReadFileTool(file_service))
        tool_registry.register(ListAttachmentsTool(file_service))
        tool_registry.register(AttachFileTool(file_service))

        # AX-14 O2: control-plane tools (org/project/member management) —
        # SaaS mode only, caller identity via ContextVar at request time.
        if settings.AUTH_REQUIRED:
            from axora.orgs.tools import (
                MemberManageTool,
                OrgOverviewTool,
                ProjectManageTool,
            )
            tool_registry.register(OrgOverviewTool())
            tool_registry.register(ProjectManageTool())
            tool_registry.register(MemberManageTool())

            # AX-22 — backoffice piloté par le chat : outils admin_*
            # auto-contenus (chaque execute() revérifie role=admin du
            # caller via ContextVar — safe sur runtime partagé).
            from axora.admin.tools import ADMIN_TOOLS
            for tool in ADMIN_TOOLS:
                tool_registry.register(tool)

        agent_runtime = AgentRuntime(tool_registry=tool_registry, llm_adapter=get_llm_adapter_routed())

        logger.info("Tenant runtime built for account %s project %s (db=%s)", account_id, project_id, db_url)
        return TenantRuntime(
            account_id=account_id,
            project_id=project_id,
            project_role=project_role,
            manifest_path=manifest_path,
            engine=engine,
            session_factory=session_factory,
            semantic_service=semantic_service,
            schema=schema,
            observation_store=observation_store,
            conversation_store=conversation_store,
            file_service=file_service,
            tool_registry=tool_registry,
            view_registry=view_registry,
            agent_runtime=agent_runtime,
        )

    async def evict(self, workspace_id: str) -> None:
        runtime = self._runtimes.pop(workspace_id, None)
        if runtime is not None:
            await runtime.dispose()


tenant_manager = TenantManager()

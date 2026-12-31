"""OrgService — organizations, projects, memberships (AX-14).

Single source of truth for "who can use which workspace". The tenant
runtime only ever sees a resolved `Project` (db_url + manifest + dir) —
it never knows about orgs.
"""

from __future__ import annotations

import asyncio
import logging
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from axora.auth.service import Account, accounts_table
from axora.billing.service import billing_service as _billing_service
from axora.config import settings
from axora.orgs.models import (
    ensure_org_schema,
    organization_members_table,
    organizations_table,
    project_members_table,
    projects_table,
    org_invites_table,
)
from axora.platform.control_db import ControlSessionLocal, engine as control_engine

logger = logging.getLogger("axora.orgs")

ORG_ROLES = ("owner", "admin", "member")
PROJECT_ROLES = ("viewer", "editor", "admin")


class OrgError(Exception):
    pass


class ProjectAccessDenied(OrgError):
    pass


@dataclass
class Project:
    id: str
    org_id: str
    name: str
    slug: str
    dir_path: str
    db_url: str
    manifest_path: str
    status: str
    created_by: str
    created_at: Any = None


@dataclass
class OrgContext:
    """What routes need after resolving an account: org + default project.

    `project`/`project_role` are None when the caller is an org member with
    no accessible workspace yet — resolve_project() decides per request.
    """

    org_id: str
    org_role: str
    project: Project | None
    project_role: str | None


_BOOTSTRAP_MANIFEST = """model:
  name: bootstrap_onboarding
  version: "0.0"
  description: >
    Modèle vide — session d'onboarding from scratch en cours.
    L'agent doit interviewer l'utilisateur puis proposer un modèle via design_model.
  entities: {}
"""


def _sqlite_storage_bytes(db_url: str) -> int:
    """Sum axora_files.size_bytes for sqlite project DBs (AX-15 quota display).

    Returns 0 for non-sqlite URLs or missing tables — never raises."""
    if not db_url.startswith("sqlite"):
        return 0
    path = db_url.split("///", 1)[-1]
    try:
        import sqlite3
        conn = sqlite3.connect(path)
        try:
            row = conn.execute(
                "SELECT COALESCE(SUM(size_bytes),0) FROM axora_files"
            ).fetchone()
            return int(row[0] or 0)
        except sqlite3.Error:
            return 0
        finally:
            conn.close()
    except Exception:  # noqa: BLE001
        return 0


def _slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return (slug or "projet")[:60]


class OrgService:
    def __init__(self, session_factory=ControlSessionLocal, engine=None, tenants_root: Path | None = None, billing=None) -> None:
        self._session_factory = session_factory
        self._engine = engine
        self._billing = billing
        self._schema_ready = False
        self.tenants_root = tenants_root or Path("data/tenants")
        self.orgs_root = self.tenants_root.parent / "orgs"

    async def _ensure(self) -> None:
        if not self._schema_ready:
            await ensure_org_schema(self._engine or control_engine)
            self._schema_ready = True

    # ---------- row helpers ----------

    @staticmethod
    def _row_to_project(row: Any) -> Project:
        return Project(
            id=row.id, org_id=row.org_id, name=row.name, slug=row.slug,
            dir_path=row.dir_path, db_url=row.db_url,
            manifest_path=row.manifest_path, status=row.status,
            created_by=row.created_by, created_at=row.created_at,
        )

    async def _membership(self, session, org_id: str, account_id: str):
        return (
            await session.execute(
                select(organization_members_table).where(
                    organization_members_table.c.org_id == org_id,
                    organization_members_table.c.account_id == account_id,
                    organization_members_table.c.status == "active",
                )
            )
        ).first()

    async def _project_member(self, session, project_id: str, account_id: str):
        return (
            await session.execute(
                select(project_members_table).where(
                    project_members_table.c.project_id == project_id,
                    project_members_table.c.account_id == account_id,
                    project_members_table.c.status == "active",
                )
            )
        ).first()

    # ---------- personal org migration (O0) ----------

    async def ensure_personal_org(self, account: Account) -> OrgContext:
        """Idempotent: every account gets an org; solos get 1 project.

        Race-safe: two concurrent first calls may both see "no membership"
        and race to insert — the unique index on organizations.owner_account_id
        makes the loser fail with IntegrityError, then retry and find the
        winner's org.
        """
        try:
            return await self._ensure_personal_org_once(account)
        except IntegrityError:
            logger.info("org: ensure_personal_org race perdue pour %s — retry", account.id)
            return await self._ensure_personal_org_once(account)

    async def _ensure_personal_org_once(self, account: Account) -> OrgContext:
        """Idempotent: every account gets an org; solos get 1 project.

        Existing accounts migrate seamlessly: their current tenant DB +
        manifest become the 'Espace principal' project — history and
        data are preserved because the project points at the SAME files.
        """
        await self._ensure()
        async with self._session_factory() as session:
            member = (
                await session.execute(
                    select(organization_members_table.c.org_id, organization_members_table.c.org_role)
                    .where(
                        organization_members_table.c.account_id == account.id,
                        organization_members_table.c.status == "active",
                    )
                    .order_by(organization_members_table.c.joined_at.asc())
                    .limit(1)
                )
            ).first()

            if member is not None:
                org_id, org_role = member.org_id, member.org_role
            else:
                org_id = str(uuid.uuid4())
                org_name = f"Espace de {account.display_name or account.email.split('@')[0]}"
                await session.execute(
                    organizations_table.insert().values(
                        id=org_id, name=org_name, owner_account_id=account.id
                    )
                )
                await session.execute(
                    organization_members_table.insert().values(
                        org_id=org_id, account_id=account.id,
                        org_role="owner", status="active",
                    )
                )
                org_role = "owner"
                logger.info("org: personal org %s created for account %s", org_id, account.id)

            # Default project = first one the caller can actually use.
            project_rows = (
                await session.execute(
                    select(projects_table)
                    .where(
                        projects_table.c.org_id == org_id,
                        projects_table.c.status == "active",
                    )
                    .order_by(projects_table.c.created_at.asc())
                )
            ).all()

            project: Project | None = None
            eff_role: str | None = None
            if not project_rows:
                if org_role not in ("owner", "admin"):
                    # Nothing to grant — caller simply has no workspace yet.
                    pass
                else:
                    project = await self._create_project_row(
                        session, org_id=org_id, name="Espace principal",
                        created_by=account.id, account=account,
                    )
                    eff_role = "admin"
            for row in project_rows:
                if project is not None:
                    break
                candidate = self._row_to_project(row)
                if org_role in ("owner", "admin"):
                    project, eff_role = candidate, "admin"
                else:
                    pm = await self._project_member(session, candidate.id, account.id)
                    if pm is not None:
                        project, eff_role = candidate, pm.role

            await session.commit()

        return OrgContext(org_id=org_id, org_role=org_role, project=project, project_role=eff_role)

    async def _create_project_row(self, session, *, org_id: str, name: str,
                                  created_by: str, account: Account | None = None,
                                  db_url: str | None = None) -> Project:
        """Insert project row + provision its workspace directory."""
        pid = str(uuid.uuid4())
        slug = _slugify(name)
        pdir = self.orgs_root / org_id / pid

        # Solo migration: reuse the account's existing tenant DB/dir so
        # nothing is lost. New org projects get a fresh sqlite DB.
        # tenant_db_url may be NULL for accounts provisioned before it was
        # persisted — fall back to the conventional tenants_root/<id> path.
        legacy_dir = self.tenants_root / created_by
        legacy_db = legacy_dir / "tenant.db"
        legacy_manifest = legacy_dir / "manifest.yaml"
        if account is not None and account.tenant_db_url:
            final_db_url = account.tenant_db_url
            final_dir = account.manifest_path.rsplit("/", 1)[0] if account.manifest_path else str(legacy_dir)
            final_manifest = account.manifest_path or str(legacy_manifest)
        elif account is not None and (legacy_db.exists() or legacy_manifest.exists()):
            final_db_url = f"sqlite+aiosqlite:///{legacy_db}"
            final_dir = str(legacy_dir)
            final_manifest = str(legacy_manifest)
        else:
            pdir.mkdir(parents=True, exist_ok=True)
            manifest_path = pdir / "manifest.yaml"
            if not manifest_path.exists():
                manifest_path.write_text(_BOOTSTRAP_MANIFEST, encoding="utf-8")
            final_db_url = db_url or f"sqlite+aiosqlite:///{pdir}/tenant.db"
            final_dir = str(pdir)
            final_manifest = str(manifest_path)

        await session.execute(
            projects_table.insert().values(
                id=pid, org_id=org_id, name=name, slug=slug,
                dir_path=final_dir, db_url=final_db_url,
                manifest_path=final_manifest, status="active",
                created_by=created_by,
            )
        )
        return Project(
            id=pid, org_id=org_id, name=name, slug=slug,
            dir_path=final_dir, db_url=final_db_url,
            manifest_path=final_manifest, status="active",
            created_by=created_by,
        )

    # ---------- access resolution ----------

    async def resolve_project(self, account_id: str, project_id: str | None = None) -> tuple[Project, str]:
        """Return (project, effective_role) for an account.

        project_id=None → the account's first active project (default
        space). Raises ProjectAccessDenied when not a member.
        """
        await self._ensure()
        async with self._session_factory() as session:
            member = (
                await session.execute(
                    select(organization_members_table.c.org_id, organization_members_table.c.org_role)
                    .where(
                        organization_members_table.c.account_id == account_id,
                        organization_members_table.c.status == "active",
                    )
                    .order_by(organization_members_table.c.joined_at.asc())
                    .limit(1)
                )
            ).first()
            if member is None:
                raise ProjectAccessDenied("Aucune organisation.")
            org_id, org_role = member.org_id, member.org_role

            if project_id:
                row = (
                    await session.execute(
                        select(projects_table).where(
                            projects_table.c.id == project_id,
                            projects_table.c.org_id == org_id,
                            projects_table.c.status == "active",
                        )
                    )
                ).first()
                if row is None:
                    raise ProjectAccessDenied("Projet introuvable dans votre organisation.")
                project = self._row_to_project(row)
            else:
                rows = (
                    await session.execute(
                        select(projects_table)
                        .where(projects_table.c.org_id == org_id, projects_table.c.status == "active")
                        .order_by(projects_table.c.created_at.asc())
                    )
                ).all()
                project = None
                if org_role in ("owner", "admin"):
                    project = self._row_to_project(rows[0]) if rows else None
                else:
                    for row in rows:
                        if await self._project_member(session, row.id, account_id) is not None:
                            project = self._row_to_project(row)
                            break
                if project is None:
                    raise ProjectAccessDenied("Aucun espace accessible.")

            if org_role in ("owner", "admin"):
                return project, "admin"
            pm = await self._project_member(session, project.id, account_id)
            if pm is None:
                raise ProjectAccessDenied(
                    f"Vous n'avez pas accès à l'espace « {project.name} »."
                )
            return project, pm.role

    # ---------- project management ----------

    async def create_project(self, account_id: str, name: str) -> Project:
        """Create a workspace in the caller's org. Owner/admin only."""
        await self._ensure()
        name = (name or "").strip()
        if not name:
            raise OrgError("Nom d'espace requis.")
        async with self._session_factory() as session:
            member = (
                await session.execute(
                    select(organization_members_table.c.org_id, organization_members_table.c.org_role)
                    .where(
                        organization_members_table.c.account_id == account_id,
                        organization_members_table.c.status == "active",
                    )
                    .order_by(organization_members_table.c.joined_at.asc())
                    .limit(1)
                )
            ).first()
            if member is None:
                raise ProjectAccessDenied("Aucune organisation.")
            org_id, org_role = member.org_id, member.org_role
            if org_role not in ("owner", "admin"):
                raise ProjectAccessDenied("Seul un owner/admin peut créer un espace.")
            await self._check_project_quota(session, org_id)
            project = await self._create_project_row(
                session, org_id=org_id, name=name[:160], created_by=account_id,
            )
            await session.commit()
        logger.info("org: project %s '%s' created in org %s", project.id, project.name, org_id)
        return project

    async def _check_project_quota(self, session, org_id: str) -> None:
        """Quota d'espaces par plan — le payeur est le owner de l'org.

        Plan résolu via la subscription de organizations.owner_account_id ;
        limite via plan_limits (backoffice) → PLAN_LIMITS_JSON → illimité.
        -1 = illimité. Erreur de lecture → fail-open (log warning).
        """
        billing = self._billing or _billing_service
        try:
            owner_id = (
                await session.execute(
                    select(organizations_table.c.owner_account_id).where(
                        organizations_table.c.id == org_id
                    )
                )
            ).scalar()
            plan = None
            if owner_id:
                sub = await billing.subscription(owner_id)
                plan = (sub or {}).get("plan")
            limit = await billing.plan_limit(plan, "max_projects")
            if limit is None or limit < 0:
                return
            count = (
                await session.execute(
                    select(func.count()).select_from(projects_table).where(
                        projects_table.c.org_id == org_id,
                        projects_table.c.status == "active",
                    )
                )
            ).scalar() or 0
            if count >= limit:
                raise OrgError(
                    f"Quota d'espaces atteint ({limit} max pour le plan "
                    f"{(plan or 'default')}). Archivez un espace ou passez "
                    "à un plan supérieur."
                )
        except OrgError:
            raise
        except Exception:  # noqa: BLE001
            logger.warning("project quota check failed — création autorisée", exc_info=True)

    # ---------- project management helpers ----------

    async def _caller_org_id(self, session, account_id: str) -> tuple[str, str]:
        caller = await self._caller_org_role(session, account_id)
        if caller is None:
            raise ProjectAccessDenied("Aucune organisation.")
        return caller

    async def _require_project_admin(self, session, account_id: str, project_id: str) -> tuple[str, str]:
        """Org owner/admin, or project admin — for workspace-level actions."""
        org_id, org_role = await self._caller_org_id(session, account_id)
        proj = (
            await session.execute(
                select(projects_table).where(
                    projects_table.c.id == project_id,
                    projects_table.c.org_id == org_id,
                    projects_table.c.status == "active",
                )
            )
        ).first()
        if proj is None:
            raise OrgError("Projet introuvaut dans votre organisation.")
        if org_role in ("owner", "admin"):
            return org_id, "admin"
        pm = await self._project_member(session, project_id, account_id)
        if pm is None or pm.role != "admin":
            raise ProjectAccessDenied("Droit insuffisant sur cet espace.")
        return org_id, "admin"

    async def find_project(self, account_id: str, ref: str) -> Project:
        """Resolve a project by id, slug or name within the caller's org."""
        ref = (ref or "").strip()
        if not ref:
            raise OrgError("Espace requis (nom ou id).")
        await self._ensure()
        async with self._session_factory() as session:
            org_id, _ = await self._caller_org_id(session, account_id)
            row = (
                await session.execute(
                    select(projects_table).where(
                        projects_table.c.org_id == org_id,
                        projects_table.c.status == "active",
                        (projects_table.c.id == ref)
                        | (projects_table.c.slug == ref.lower())
                        | (projects_table.c.name == ref),
                    )
                )
            ).first()
            if row is None:
                raise OrgError(f"Espace « {ref} » introuvable — voir org_overview.")
            return self._row_to_project(row)

    async def rename_project(self, account_id: str, project_id: str, name: str) -> Project:
        name = (name or "").strip()
        if not name:
            raise OrgError("Nom requis.")
        await self._ensure()
        async with self._session_factory() as session:
            await self._require_project_admin(session, account_id, project_id)
            await session.execute(
                projects_table.update()
                .where(projects_table.c.id == project_id)
                .values(name=name[:160])
            )
            await session.commit()
        row_project = await self.find_project(account_id, project_id)
        return row_project

    async def archive_project(self, account_id: str, project_id: str) -> None:
        """Archive a workspace — data is kept, deferred drop per spec."""
        await self._ensure()
        async with self._session_factory() as session:
            org_id, _ = await self._require_project_admin(session, account_id, project_id)
            active = (
                await session.execute(
                    select(projects_table.c.id).where(
                        projects_table.c.org_id == org_id,
                        projects_table.c.status == "active",
                    )
                )
            ).all()
            if len(active) <= 1:
                raise OrgError("Impossible d'archiver le dernier espace actif.")
            await session.execute(
                projects_table.update()
                .where(projects_table.c.id == project_id)
                .values(status="archived", archived_at=datetime.now(timezone.utc))
            )
            await session.commit()
        logger.info("org: project %s archived by %s", project_id, account_id)

    async def find_member(self, account_id: str, ref: str) -> str:
        """Resolve a member to account_id by email or account id."""
        ref = (ref or "").strip()
        if not ref:
            raise OrgError("Membre requis (email ou id).")
        await self._ensure()
        async with self._session_factory() as session:
            org_id, _ = await self._caller_org_id(session, account_id)
            if "@" not in ref:
                # account id — must be an org member
                pm = await self._membership(session, org_id, ref)
                if pm is None:
                    raise OrgError("Ce compte n'est pas membre de l'organisation.")
                return ref
            row = (
                await session.execute(
                    select(accounts_table.c.id)
                    .where(accounts_table.c.email == ref.lower())
                )
            ).first()
            if row is None:
                raise OrgError(f"Aucun compte pour « {ref} ».")
            if await self._membership(session, org_id, row.id) is None:
                raise OrgError(f"« {ref} » n'est pas membre de l'organisation.")
            return row.id

    async def accept_pending_invites(self, account: Account) -> int:
        """Accept org_invites matching the account email (called at login).

        Returns the number of invites accepted. Solo accounts keep their
        personal org only if no invite targets them; invited users join the
        inviting org (their personal org is left as-is if it has other
        members — personal orgs are single-member by construction)."""
        await self._ensure()
        email = (account.email or "").strip().lower()
        accepted = 0
        async with self._session_factory() as session:
            invites = (
                await session.execute(
                    select(org_invites_table).where(
                        org_invites_table.c.email == email,
                        org_invites_table.c.status == "pending",
                    )
                )
            ).all()
            for inv in invites:
                # One org per account: an existing membership in another org
                # blocks the invite UNLESS it is a solo personal org — then
                # the user migrates into the inviting org automatically.
                existing = (
                    await session.execute(
                        select(
                            organization_members_table.c.org_id,
                            organization_members_table.c.org_role,
                        )
                        .where(
                            organization_members_table.c.account_id == account.id,
                            organization_members_table.c.status == "active",
                        )
                        .order_by(organization_members_table.c.joined_at.asc())
                        .limit(1)
                    )
                ).first()
                if existing is not None and existing.org_id != inv.org_id:
                    others = (
                        await session.execute(
                            select(organization_members_table.c.account_id)
                            .where(
                                organization_members_table.c.org_id == existing.org_id,
                                organization_members_table.c.status == "active",
                            )
                        )
                    ).all()
                    is_personal = existing.org_role == "owner" and len(others) == 1
                    if not is_personal:
                        await session.execute(
                            org_invites_table.update()
                            .where(org_invites_table.c.id == inv.id)
                            .values(status="revoked")
                        )
                        continue
                    await session.execute(
                        organization_members_table.update()
                        .where(
                            organization_members_table.c.org_id == existing.org_id,
                            organization_members_table.c.account_id == account.id,
                        )
                        .values(status="removed")
                    )
                # portable upsert: check then insert
                mem = await self._membership(session, inv.org_id, account.id)
                if mem is None:
                    await session.execute(
                        organization_members_table.insert().values(
                            org_id=inv.org_id, account_id=account.id,
                            org_role=inv.org_role or "member", status="active",
                        )
                    )
                if inv.project_id:
                    pm = await self._project_member(session, inv.project_id, account.id)
                    if pm is None:
                        await session.execute(
                            project_members_table.insert().values(
                                project_id=inv.project_id, account_id=account.id,
                                role=inv.role or "editor", status="active",
                                invited_by=inv.created_by,
                            )
                        )
                    else:
                        await session.execute(
                            project_members_table.update()
                            .where(
                                project_members_table.c.project_id == inv.project_id,
                                project_members_table.c.account_id == account.id,
                            )
                            .values(role=inv.role or "editor", status="active")
                        )
                await session.execute(
                    org_invites_table.update()
                    .where(org_invites_table.c.id == inv.id)
                    .values(status="accepted")
                )
                accepted += 1
            await session.commit()
        if accepted:
            logger.info("org: %d invite(s) accepted for %s", accepted, email)
        return accepted

    async def org_overview(self, account_id: str) -> dict[str, Any]:
        """Org identity + caller role + visible projects."""
        await self._ensure()
        async with self._session_factory() as session:
            member = (
                await session.execute(
                    select(organization_members_table.c.org_id, organization_members_table.c.org_role)
                    .where(
                        organization_members_table.c.account_id == account_id,
                        organization_members_table.c.status == "active",
                    )
                    .order_by(organization_members_table.c.joined_at.asc())
                    .limit(1)
                )
            ).first()
            if member is None:
                return {"org_id": None, "org_role": None, "projects": []}
            org_row = (
                await session.execute(
                    select(organizations_table).where(organizations_table.c.id == member.org_id)
                )
            ).first()
            org_name = org_row.name if org_row else None
        projects = await self.list_projects(account_id)
        return {
            "org_id": member.org_id,
            "org_name": org_name,
            "org_role": member.org_role,
            "projects": projects,
        }

    async def list_projects(self, account_id: str) -> list[dict[str, Any]]:
        """All projects visible to the account, with effective role."""
        await self._ensure()
        async with self._session_factory() as session:
            member = (
                await session.execute(
                    select(organization_members_table.c.org_id, organization_members_table.c.org_role)
                    .where(
                        organization_members_table.c.account_id == account_id,
                        organization_members_table.c.status == "active",
                    )
                    .order_by(organization_members_table.c.joined_at.asc())
                    .limit(1)
                )
            ).first()
            if member is None:
                return []
            org_id, org_role = member.org_id, member.org_role
            rows = (
                await session.execute(
                    select(projects_table)
                    .where(projects_table.c.org_id == org_id, projects_table.c.status == "active")
                    .order_by(projects_table.c.created_at.asc())
                )
            ).all()
            out = []
            for row in rows:
                p = self._row_to_project(row)
                if org_role in ("owner", "admin"):
                    role = "admin"
                else:
                    pm = await self._project_member(session, p.id, account_id)
                    if pm is None:
                        continue
                    role = pm.role
                out.append({
                    "id": p.id, "name": p.name, "slug": p.slug,
                    "role": role, "status": p.status,
                    "storage_bytes": await asyncio.to_thread(_sqlite_storage_bytes, p.db_url),
                    "created_at": p.created_at.isoformat() if p.created_at else None,
                })
            return out

    # ---------- member management (O1) ----------

    async def _caller_org_role(self, session, account_id: str) -> tuple[str, str] | None:
        row = (
            await session.execute(
                select(organization_members_table.c.org_id, organization_members_table.c.org_role)
                .where(
                    organization_members_table.c.account_id == account_id,
                    organization_members_table.c.status == "active",
                )
                .order_by(organization_members_table.c.joined_at.asc())
                .limit(1)
            )
        ).first()
        return (row.org_id, row.org_role) if row else None

    async def _require_org_admin(self, session, account_id: str) -> tuple[str, str]:
        caller = await self._caller_org_role(session, account_id)
        if caller is None:
            raise ProjectAccessDenied("Aucune organisation.")
        org_id, org_role = caller
        if org_role not in ("owner", "admin"):
            raise ProjectAccessDenied("Seul un owner/admin peut gérer les membres.")
        return org_id, org_role

    async def list_members(self, account_id: str) -> dict[str, Any]:
        """Org members with their per-project roles."""
        await self._ensure()
        async with self._session_factory() as session:
            caller = await self._caller_org_role(session, account_id)
            if caller is None:
                return {"org_id": None, "members": []}
            org_id, _ = caller
            org_members = (
                await session.execute(
                    select(organization_members_table).where(
                        organization_members_table.c.org_id == org_id,
                        organization_members_table.c.status == "active",
                    )
                )
            ).all()
            account_ids = [m.account_id for m in org_members]
            accounts = {}
            if account_ids:
                acc_rows = (
                    await session.execute(
                        select(accounts_table.c.id, accounts_table.c.email, accounts_table.c.display_name)
                        .where(accounts_table.c.id.in_(account_ids))
                    )
                ).all()
                accounts = {r.id: {"email": r.email, "display_name": r.display_name} for r in acc_rows}
            org_project_ids = {
                r.id for r in (
                    await session.execute(
                        select(projects_table.c.id).where(projects_table.c.org_id == org_id)
                    )
                ).all()
            }
            pm_rows = (
                await session.execute(
                    select(project_members_table).where(
                        project_members_table.c.account_id.in_(account_ids or ["-"]),
                        project_members_table.c.project_id.in_(org_project_ids or {"-"}),
                        project_members_table.c.status == "active",
                    )
                )
            ).all() if account_ids else []
            pm_by_account: dict[str, list[dict]] = {}
            for pm in pm_rows:
                pm_by_account.setdefault(pm.account_id, []).append(
                    {"project_id": pm.project_id, "role": pm.role}
                )
            members = []
            for m in org_members:
                acc = accounts.get(m.account_id, {})
                members.append({
                    "account_id": m.account_id,
                    "email": acc.get("email"),
                    "display_name": acc.get("display_name"),
                    "org_role": m.org_role,
                    "projects": pm_by_account.get(m.account_id, []),
                })
            return {"org_id": org_id, "members": members}

    async def add_member(
        self, account_id: str, email: str, *,
        project_id: str | None = None, project_role: str = "editor",
    ) -> dict[str, Any]:
        """Add an existing account to the org (+ optional project role).

        Unknown emails get a pending invite row instead (accepted at next
        login via the invite flow — O2)."""
        email = (email or "").strip().lower()
        if not email:
            raise OrgError("Email requis.")
        if project_role not in PROJECT_ROLES:
            raise OrgError(f"Rôle invalide — attendu: {', '.join(PROJECT_ROLES)}")
        await self._ensure()
        async with self._session_factory() as session:
            org_id, _ = await self._require_org_admin(session, account_id)

            target = (
                await session.execute(
                    select(accounts_table.c.id).where(accounts_table.c.email == email)
                )
            ).first()
            if target is None:
                token = uuid.uuid4().hex + uuid.uuid4().hex
                await session.execute(
                    org_invites_table.insert().values(
                        id=str(uuid.uuid4()), org_id=org_id, email=email,
                        project_id=project_id, role=project_role,
                        org_role="member", token=token,
                        created_by=account_id,
                    )
                )
                await session.commit()
                return {"status": "invited", "email": email}

            target_id = target.id
            # One org per account. A solo user (owner of a single-member
            # personal org) is migrated automatically; anyone in a real
            # team org is refused.
            other = (
                await session.execute(
                    select(
                        organization_members_table.c.org_id,
                        organization_members_table.c.org_role,
                    )
                    .where(
                        organization_members_table.c.account_id == target_id,
                        organization_members_table.c.status == "active",
                        organization_members_table.c.org_id != org_id,
                    )
                    .order_by(organization_members_table.c.joined_at.asc())
                    .limit(1)
                )
            ).first()
            if other is not None:
                member_count = (
                    await session.execute(
                        select(organization_members_table.c.account_id)
                        .where(
                            organization_members_table.c.org_id == other.org_id,
                            organization_members_table.c.status == "active",
                        )
                    )
                ).all()
                is_personal = other.org_role == "owner" and len(member_count) == 1
                if not is_personal:
                    raise OrgError(
                        "Ce compte appartient déjà à une autre organisation."
                    )
                await session.execute(
                    organization_members_table.update()
                    .where(
                        organization_members_table.c.org_id == other.org_id,
                        organization_members_table.c.account_id == target_id,
                    )
                    .values(status="removed")
                )
                logger.info("org: %s left personal org %s (joined %s)",
                            target_id, other.org_id, org_id)
            existing = await self._membership(session, org_id, target_id)
            if existing is None:
                await session.execute(
                    organization_members_table.insert().values(
                        org_id=org_id, account_id=target_id,
                        org_role="member", status="active",
                    )
                )
            if project_id:
                proj = (
                    await session.execute(
                        select(projects_table.c.id).where(
                            projects_table.c.id == project_id,
                            projects_table.c.org_id == org_id,
                            projects_table.c.status == "active",
                        )
                    )
                ).first()
                if proj is None:
                    raise OrgError("Projet introuvable dans votre organisation.")
                pm = await self._project_member(session, project_id, target_id)
                if pm is None:
                    await session.execute(
                        project_members_table.insert().values(
                            project_id=project_id, account_id=target_id,
                            role=project_role, status="active",
                            invited_by=account_id,
                        )
                    )
                else:
                    await session.execute(
                        project_members_table.update()
                        .where(
                            project_members_table.c.project_id == project_id,
                            project_members_table.c.account_id == target_id,
                        )
                        .values(role=project_role, status="active")
                    )
            await session.commit()
        logger.info("org: member %s added to org %s (project=%s role=%s)",
                    target_id, org_id, project_id, project_role)
        return {"status": "added", "account_id": target_id, "email": email}

    async def set_project_role(
        self, account_id: str, project_id: str, member_account_id: str, role: str,
    ) -> dict[str, Any]:
        """Change a member's role on a project. Org owner/admin or project admin."""
        if role not in PROJECT_ROLES:
            raise OrgError(f"Rôle invalide — attendu: {', '.join(PROJECT_ROLES)}")
        await self._ensure()
        async with self._session_factory() as session:
            caller = await self._caller_org_role(session, account_id)
            if caller is None:
                raise ProjectAccessDenied("Aucune organisation.")
            org_id, org_role = caller
            proj = (
                await session.execute(
                    select(projects_table).where(
                        projects_table.c.id == project_id,
                        projects_table.c.org_id == org_id,
                        projects_table.c.status == "active",
                    )
                )
            ).first()
            if proj is None:
                raise OrgError("Projet introuvable dans votre organisation.")
            if org_role not in ("owner", "admin"):
                # Project admins may manage roles on their own project.
                my_pm = await self._project_member(session, project_id, account_id)
                if my_pm is None or my_pm.role != "admin":
                    raise ProjectAccessDenied("Droit insuffisant sur cet espace.")
            target_pm = await self._project_member(session, project_id, member_account_id)
            if target_pm is None:
                # Ensure org membership exists, then create the assignment.
                if await self._membership(session, org_id, member_account_id) is None:
                    raise OrgError("Ce compte n'est pas membre de l'organisation.")
                await session.execute(
                    project_members_table.insert().values(
                        project_id=project_id, account_id=member_account_id,
                        role=role, status="active", invited_by=account_id,
                    )
                )
            else:
                await session.execute(
                    project_members_table.update()
                    .where(
                        project_members_table.c.project_id == project_id,
                        project_members_table.c.account_id == member_account_id,
                    )
                    .values(role=role)
                )
            await session.commit()
        return {"project_id": project_id, "account_id": member_account_id, "role": role}

    async def remove_member(
        self, account_id: str, member_account_id: str, *, project_id: str | None = None,
    ) -> dict[str, Any]:
        """Remove a project assignment, or org membership entirely."""
        await self._ensure()
        async with self._session_factory() as session:
            caller = await self._caller_org_role(session, account_id)
            if caller is None:
                raise ProjectAccessDenied("Aucune organisation.")
            org_id, org_role = caller
            if org_role not in ("owner", "admin"):
                if project_id is None:
                    raise ProjectAccessDenied("Seul un owner/admin peut gérer les membres.")
                # Project admins may remove members from their own project.
                my_pm = await self._project_member(session, project_id, account_id)
                if my_pm is None or my_pm.role != "admin":
                    raise ProjectAccessDenied("Droit insuffisant sur cet espace.")
            if member_account_id == account_id and org_role == "owner":
                raise OrgError("Le owner ne peut pas se retirer lui-même.")
            if project_id:
                proj = (
                    await session.execute(
                        select(projects_table.c.id).where(
                            projects_table.c.id == project_id,
                            projects_table.c.org_id == org_id,
                        )
                    )
                ).first()
                if proj is None:
                    raise OrgError("Projet introuvable.")
                await session.execute(
                    project_members_table.update()
                    .where(
                        project_members_table.c.project_id == project_id,
                        project_members_table.c.account_id == member_account_id,
                    )
                    .values(status="removed")
                )
            else:
                org_pids = [
                    r.id for r in (
                        await session.execute(
                            select(projects_table.c.id).where(projects_table.c.org_id == org_id)
                        )
                    ).all()
                ]
                if org_pids:
                    await session.execute(
                        project_members_table.update()
                        .where(
                            project_members_table.c.account_id == member_account_id,
                            project_members_table.c.project_id.in_(org_pids),
                        )
                        .values(status="removed")
                    )
                await session.execute(
                    organization_members_table.update()
                    .where(
                        organization_members_table.c.org_id == org_id,
                        organization_members_table.c.account_id == member_account_id,
                    )
                    .values(status="removed")
                )
            await session.commit()
        return {"removed": member_account_id, "project_id": project_id}


org_service = OrgService()

"""Org persistence (control plane — shared DB with accounts/billing).

`projects` rows carry everything needed to rebuild a tenant runtime:
`dir_path` (workspace files), `db_url` (business data), `manifest_path`
(semantic model). Keeping them here — not on `accounts` — is what lets
one account own N isolated workspaces.
"""

from __future__ import annotations

from sqlalchemy import (
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    String,
    Table,
    func,
    select,
    text,
)

metadata = MetaData()

organizations_table = Table(
    "organizations",
    metadata,
    Column("id", String(36), primary_key=True),
    Column("name", String(160), nullable=False),
    Column("owner_account_id", String(36), nullable=False, index=True),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
)

# Un compte ne peut posséder qu'une org (son espace personnel) —
# empêche la race ensure_personal_org de créer des orgs en double.
Index("uq_organizations_owner", organizations_table.c.owner_account_id, unique=True)

organization_members_table = Table(
    "organization_members",
    metadata,
    Column("org_id", String(36), ForeignKey("organizations.id"), primary_key=True),
    Column("account_id", String(36), primary_key=True),
    Column("org_role", String(16), nullable=False, default="member"),  # owner|admin|member
    Column("status", String(16), nullable=False, default="active"),    # active|invited|removed
    Column("joined_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
)

projects_table = Table(
    "projects",
    metadata,
    Column("id", String(36), primary_key=True),
    Column("org_id", String(36), ForeignKey("organizations.id"), nullable=False, index=True),
    Column("name", String(160), nullable=False),
    Column("slug", String(80), nullable=False),
    Column("dir_path", String(500), nullable=False),       # workspace files (manifests, YAML)
    Column("db_url", String(500), nullable=False),         # business database
    Column("manifest_path", String(500), nullable=False),  # semantic manifest
    Column("status", String(16), nullable=False, default="active"),  # active|archived
    Column("created_by", String(36), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("archived_at", DateTime(timezone=True), nullable=True),
)

project_members_table = Table(
    "project_members",
    metadata,
    Column("project_id", String(36), ForeignKey("projects.id"), primary_key=True),
    Column("account_id", String(36), primary_key=True),
    Column("role", String(16), nullable=False, default="editor"),  # viewer|editor|admin
    Column("status", String(16), nullable=False, default="active"), # active|invited|removed
    Column("invited_by", String(36), nullable=True),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
)

org_invites_table = Table(
    "org_invites",
    metadata,
    Column("id", String(36), primary_key=True),
    Column("org_id", String(36), ForeignKey("organizations.id"), nullable=False, index=True),
    Column("email", String(255), nullable=False),
    Column("project_id", String(36), nullable=True),   # NULL = org-level invite
    Column("role", String(16), nullable=False, default="editor"),
    Column("org_role", String(16), nullable=False, default="member"),
    Column("token", String(80), nullable=False, unique=True),
    Column("status", String(16), nullable=False, default="pending"),  # pending|accepted|revoked|expired
    Column("expires_at", DateTime(timezone=True), nullable=True),
    Column("created_by", String(36), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
)

Index("ix_projects_org", projects_table.c.org_id)


async def ensure_org_schema(engine) -> None:
    """Idempotent — safe under multi-worker."""
    async with engine.begin() as conn:
        await conn.run_sync(lambda c: metadata.create_all(c, checkfirst=True))
        # create_all ne ajoute pas les index sur tables existantes —
        # création explicite idempotente (SQLite + Postgres).
        await conn.execute(
            text(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_organizations_owner "
                "ON organizations(owner_account_id)"
            )
        )

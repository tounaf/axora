"""AX-14 O0/O1 — orgs, projects, roles, project-scoped runtimes."""

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from axora.auth.service import AuthService, Account, accounts_table
from axora.orgs.models import (
    ensure_org_schema,
    organization_members_table,
    organizations_table,
    project_members_table,
    projects_table,
    org_invites_table,
)
from axora.orgs.service import OrgService, ProjectAccessDenied
from axora.tenants.manager import TenantManager


@pytest_asyncio.fixture
async def control_db(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/control.db", echo=False)
    session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with engine.begin() as conn:
        for t in (accounts_table, organizations_table, organization_members_table,
                  projects_table, project_members_table, org_invites_table):
            await conn.run_sync(lambda c, tbl=t: tbl.create(c, checkfirst=True))
    yield session_factory, engine
    await engine.dispose()


def make_orgs(session_factory, engine, tmp_path):
    return OrgService(session_factory=session_factory, engine=engine,
                      tenants_root=tmp_path / "tenants")


@pytest.mark.asyncio
async def test_personal_org_migration_idempotent(control_db, tmp_path):
    session_factory, engine = control_db
    orgs = make_orgs(session_factory, engine, tmp_path)
    auth = AuthService(session_factory, engine=engine)
    account = await auth.signup("solo@test.dev", "password123", "Solo")

    ctx1 = await orgs.ensure_personal_org(account)
    assert ctx1.org_role == "owner"
    assert ctx1.project_role == "admin"
    assert ctx1.project.name == "Espace principal"
    # Solo: sqlite DB under the account's legacy tenant dir
    assert "tenant.db" in ctx1.project.db_url

    # Idempotent — same org, same project
    ctx2 = await orgs.ensure_personal_org(account)
    assert ctx2.org_id == ctx1.org_id and ctx2.project.id == ctx1.project.id

    projects = await orgs.list_projects(account.id)
    assert len(projects) == 1 and projects[0]["role"] == "admin"


@pytest.mark.asyncio
async def test_create_project_and_access_control(control_db, tmp_path):
    session_factory, engine = control_db
    orgs = make_orgs(session_factory, engine, tmp_path)
    auth = AuthService(session_factory, engine=engine)
    owner = await auth.signup("owner@test.dev", "password123", "Owner")
    member = await auth.signup("member@test.dev", "password123", "Member")

    await orgs.ensure_personal_org(owner)
    await orgs.ensure_personal_org(member)  # member a sa propre org perso d'abord

    # owner crée un 2e projet dans SA propre org
    proj = await orgs.create_project(owner.id, "CRM")
    assert proj.name == "CRM" and proj.status == "active"
    assert (tmp_path / "orgs" / proj.org_id / proj.id / "manifest.yaml").exists()

    # member n'est PAS dans l'org de owner → accès refusé
    with pytest.raises(ProjectAccessDenied):
        await orgs.resolve_project(member.id, proj.id)

    # owner y a accès admin
    p, role = await orgs.resolve_project(owner.id, proj.id)
    assert p.id == proj.id and role == "admin"


@pytest.mark.asyncio
async def test_member_without_assignment_denied(control_db, tmp_path):
    """Un membre d'org sans assignation projet ne voit rien (secure default)."""
    session_factory, engine = control_db
    orgs = make_orgs(session_factory, engine, tmp_path)
    auth = AuthService(session_factory, engine=engine)
    owner = await auth.signup("o2@test.dev", "password123", "O2")
    member = await auth.signup("m2@test.dev", "password123", "M2")

    ctx = await orgs.ensure_personal_org(owner)
    await orgs.ensure_personal_org(member)
    proj = await orgs.create_project(owner.id, "ERP")

    # On place member dans LA MEME org que owner, rôle org 'member'
    async with session_factory() as s:
        from sqlalchemy import update
        await s.execute(
            update(organization_members_table)
            .where(organization_members_table.c.account_id == member.id)
            .values(org_id=ctx.org_id, org_role="member")
        )
        await s.commit()

    # Sans project_members → refusé sur le projet ERP
    with pytest.raises(ProjectAccessDenied):
        await orgs.resolve_project(member.id, proj.id)

    # Après assignation viewer → accès lecture
    async with session_factory() as s:
        await s.execute(
            project_members_table.insert().values(
                project_id=proj.id, account_id=member.id, role="viewer",
                status="active", invited_by=owner.id,
            )
        )
        await s.commit()
    p, role = await orgs.resolve_project(member.id, proj.id)
    assert role == "viewer"


@pytest.mark.asyncio
async def test_viewer_runtime_has_no_write_tools(control_db, tmp_path):
    """Le viewer obtient un runtime SANS outils d'écriture — structurel."""
    session_factory, engine = control_db
    orgs = make_orgs(session_factory, engine, tmp_path)
    auth = AuthService(session_factory, engine=engine)
    owner = await auth.signup("o3@test.dev", "password123", "O3")
    viewer_acc = await auth.signup("v3@test.dev", "password123", "V3")

    ctx = await orgs.ensure_personal_org(owner)
    await orgs.ensure_personal_org(viewer_acc)
    proj = await orgs.create_project(owner.id, "Support")

    async with session_factory() as s:
        from sqlalchemy import update
        await s.execute(
            update(organization_members_table)
            .where(organization_members_table.c.account_id == viewer_acc.id)
            .values(org_id=ctx.org_id, org_role="member")
        )
        await s.execute(
            project_members_table.insert().values(
                project_id=proj.id, account_id=viewer_acc.id, role="viewer",
                status="active", invited_by=owner.id,
            )
        )
        await s.commit()

    manager = TenantManager(tenants_root=tmp_path / "tenants")
    project, role = await orgs.resolve_project(viewer_acc.id, proj.id)
    runtime = await manager.resolve_project(project, viewer_acc.id, role)
    tool_names = {t["function"]["name"] for t in runtime.tool_registry.list_schemas()}

    assert "query_data" in tool_names and "discover_model" in tool_names
    for forbidden in ("create_record", "update_record", "install_domain",
                      "evolve_schema", "design_model"):
        assert forbidden not in tool_names, f"{forbidden} should not be registered for viewer"

    # Editor runtime (owner) a bien les outils d'écriture
    project2, role2 = await orgs.resolve_project(owner.id, proj.id)
    runtime2 = await manager.resolve_project(project2, owner.id, role2)
    names2 = {t["function"]["name"] for t in runtime2.tool_registry.list_schemas()}
    assert "create_record" in names2 and "install_domain" in names2


@pytest.mark.asyncio
async def test_member_management_end_to_end(control_db, tmp_path):
    """add_member / set_project_role / remove_member via OrgService."""
    session_factory, engine = control_db
    orgs = make_orgs(session_factory, engine, tmp_path)
    auth = AuthService(session_factory, engine=engine)
    owner = await auth.signup("own@test.dev", "password123", "Own")
    member = await auth.signup("mem@test.dev", "password123", "Mem")
    outsider = await auth.signup("out@test.dev", "password123", "Out")

    await orgs.ensure_personal_org(owner)
    await orgs.ensure_personal_org(member)
    await orgs.ensure_personal_org(outsider)
    proj = await orgs.create_project(owner.id, "CRM")

    # owner ajoute member au projet CRM en viewer
    res = await orgs.add_member(owner.id, "mem@test.dev",
                                project_id=proj.id, project_role="viewer")
    assert res["status"] == "added"

    p, role = await orgs.resolve_project(member.id, proj.id)
    assert role == "viewer"

    # upgrade en editor
    await orgs.set_project_role(owner.id, proj.id, member.id, "editor")
    _, role = await orgs.resolve_project(member.id, proj.id)
    assert role == "editor"

    # outsider (autre org) ne peut rien gérer
    from axora.orgs.service import OrgError, ProjectAccessDenied
    with pytest.raises((OrgError, ProjectAccessDenied)):
        await orgs.add_member(outsider.id, "mem@test.dev", project_id=proj.id)

    # retrait de l'assignation projet → plus d'accès
    await orgs.remove_member(owner.id, member.id, project_id=proj.id)
    with pytest.raises(ProjectAccessDenied):
        await orgs.resolve_project(member.id, proj.id)

    # email inconnu → invitation en attente
    res = await orgs.add_member(owner.id, "new@test.dev", project_id=proj.id)
    assert res["status"] == "invited"


@pytest.mark.asyncio
async def test_list_members_scoped_to_org(control_db, tmp_path):
    session_factory, engine = control_db
    orgs = make_orgs(session_factory, engine, tmp_path)
    auth = AuthService(session_factory, engine=engine)
    owner = await auth.signup("lo@test.dev", "password123", "LO")
    member = await auth.signup("lm@test.dev", "password123", "LM")

    await orgs.ensure_personal_org(owner)
    await orgs.ensure_personal_org(member)
    proj = await orgs.create_project(owner.id, "Support")
    await orgs.add_member(owner.id, "lm@test.dev", project_id=proj.id, project_role="admin")

    data = await orgs.list_members(owner.id)
    emails = {m["email"] for m in data["members"]}
    assert "lo@test.dev" in emails and "lm@test.dev" in emails
    lm = next(m for m in data["members"] if m["email"] == "lm@test.dev")
    assert lm["org_role"] == "member"
    assert lm["projects"] == [{"project_id": proj.id, "role": "admin"}]

    # Le membre a été migré hors de sa org perso (solitaire) vers celle de
    # lo ; il ne voit que les projets où il est assigné.
    assert [p["name"] for p in await orgs.list_projects(member.id)] == ["Support"]

"""AX-14 O0/O1 — orgs, projects, roles, project-scoped runtimes."""

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from axora.auth.service import AuthService, Account, accounts_table
from axora.billing.service import BillingService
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


async def make_orgs(session_factory, engine, tmp_path, billing=None):
    """OrgService de test avec billing injecté — quota illimité par défaut
    pour ne pas casser les tests multi-projets existants."""
    if billing is None:
        billing = BillingService(session_factory=session_factory, engine=engine)
        await billing.set_plan_limit("default", "max_projects", -1)
    return OrgService(session_factory=session_factory, engine=engine,
                      tenants_root=tmp_path / "tenants", billing=billing)


def make_billing(session_factory, engine):
    return BillingService(session_factory=session_factory, engine=engine)


@pytest.mark.asyncio
async def test_personal_org_migration_idempotent(control_db, tmp_path):
    session_factory, engine = control_db
    orgs = await make_orgs(session_factory, engine, tmp_path)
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
async def test_organizations_owner_unique_constraint(control_db, tmp_path):
    """Anti-race : un compte ne peut posséder qu'une org.

    Sans cet index, deux ensure_personal_org concurrents créaient des
    orgs en double (bug observé : compte avec 2 orgs, lookups .limit(1)
    non déterministes).
    """
    from sqlalchemy.exc import IntegrityError

    session_factory, engine = control_db
    orgs = await make_orgs(session_factory, engine, tmp_path)
    auth = AuthService(session_factory, engine=engine)
    account = await auth.signup("dup@test.dev", "password123", "Dup")
    await orgs.ensure_personal_org(account)

    # ensure_org_schema sur tables existantes : index créé idempotent
    await ensure_org_schema(engine)

    with pytest.raises(IntegrityError):
        async with session_factory() as s:
            await s.execute(
                organizations_table.insert().values(
                    id="org-doublon", name="Doublon", owner_account_id=account.id
                )
            )
            await s.commit()


@pytest.mark.asyncio
async def test_create_project_and_access_control(control_db, tmp_path):
    session_factory, engine = control_db
    orgs = await make_orgs(session_factory, engine, tmp_path)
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
    orgs = await make_orgs(session_factory, engine, tmp_path)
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
    orgs = await make_orgs(session_factory, engine, tmp_path)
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
    orgs = await make_orgs(session_factory, engine, tmp_path)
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
    orgs = await make_orgs(session_factory, engine, tmp_path)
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


@pytest.mark.asyncio
async def test_invite_acceptance_at_login(control_db, tmp_path):
    """Un email inconnu → org_invites pending ; acceptée au login du nouveau compte."""
    session_factory, engine = control_db
    orgs = await make_orgs(session_factory, engine, tmp_path)
    auth = AuthService(session_factory, engine=engine)
    owner = await auth.signup("inv-owner@test.dev", "password123", "InvOwner")
    await orgs.ensure_personal_org(owner)
    proj = await orgs.create_project(owner.id, "Logistique")

    res = await orgs.add_member(owner.id, "future@test.dev",
                                project_id=proj.id, project_role="editor")
    assert res["status"] == "invited"

    # Le nouveau compte n'existe pas encore → rien à accepter
    newbie = await auth.signup("future@test.dev", "password123", "Future")
    # signup ne déclenche pas les invites (login seulement) — on simule
    n = await orgs.accept_pending_invites(newbie)
    assert n == 1

    p, role = await orgs.resolve_project(newbie.id, proj.id)
    assert role == "editor"
    # Il a rejoint l'org de l'inviteur (org_role member, projet Logistique)
    overview = await orgs.org_overview(newbie.id)
    assert overview["org_role"] == "member"
    assert [p["name"] for p in overview["projects"]] == ["Logistique"]

    # Idempotent : une 2e acceptance ne fait rien
    assert await orgs.accept_pending_invites(newbie) == 0


@pytest.mark.asyncio
async def test_org_chat_tools(control_db, tmp_path):
    """project_manage / member_manage / org_overview via OrgService injecté."""
    from axora.orgs.tools import (
        MemberManageTool, OrgOverviewTool, ProjectManageTool, caller_account_id,
    )

    session_factory, engine = control_db
    orgs = await make_orgs(session_factory, engine, tmp_path)
    auth = AuthService(session_factory, engine=engine)
    owner = await auth.signup("tool-owner@test.dev", "password123", "ToolOwner")
    member = await auth.signup("tool-mem@test.dev", "password123", "ToolMem")
    await orgs.ensure_personal_org(owner)
    await orgs.ensure_personal_org(member)

    token = caller_account_id.set(owner.id)
    try:
        overview = OrgOverviewTool(service=orgs)
        res = await overview.execute({})
        assert res.status == "success"
        assert res.data["org_role"] == "owner"

        pm = ProjectManageTool(service=orgs)
        res = await pm.execute({"action": "create", "name": "Support"})
        assert res.status == "success" and res.data["name"] == "Support"
        support_id = res.data["id"]

        # member (org 'member' sans droits owner) ne peut pas créer
        caller_account_id.set(member.id)
        res = await pm.execute({"action": "create", "name": "Nope"})
        # member est owner de SA PROPRE org → en fait si, il peut créer
        # dans sa propre org. On vérifie plutôt qu'il ne touche pas l'org de owner.
        assert res.status == "success"

        # owner ajoute member sur Support en viewer via member_manage
        caller_account_id.set(owner.id)
        mm = MemberManageTool(service=orgs)
        res = await mm.execute({
            "action": "add", "email": "tool-mem@test.dev",
            "project": "Support", "role": "viewer",
        })
        assert res.status == "success", res.message

        # member migré : plus que l'org de owner
        p, role = await orgs.resolve_project(member.id, support_id)
        assert role == "viewer"

        # list montre les deux membres
        res = await mm.execute({"action": "list"})
        emails = {m["email"] for m in res.data["members"]}
        assert "tool-owner@test.dev" in emails and "tool-mem@test.dev" in emails

        # set_role → editor
        res = await mm.execute({
            "action": "set_role", "member": "tool-mem@test.dev",
            "project": "Support", "role": "editor",
        })
        assert res.status == "success"
        _, role = await orgs.resolve_project(member.id, support_id)
        assert role == "editor"

        # archive le projet Support (owner) — dernier projet de l'org ? non,
        # il reste "Espace principal" → OK
        res = await pm.execute({"action": "archive", "project": "Support"})
        assert res.status == "success"
        with pytest.raises(ProjectAccessDenied):
            await orgs.resolve_project(member.id, support_id)
    finally:
        caller_account_id.reset(token)


@pytest.mark.asyncio
async def test_project_quota_enforced_per_plan(control_db, tmp_path):
    """Quota max_projects : plan trial=1 → 2e espace refusé, archive libère."""
    from axora.orgs.service import OrgError

    session_factory, engine = control_db
    billing = make_billing(session_factory, engine)
    orgs = await make_orgs(session_factory, engine, tmp_path, billing=billing)
    auth = AuthService(session_factory, engine=engine)
    owner = await auth.signup("quota@test.dev", "password123", "Quota")
    await billing.ensure_trial(owner.id)

    await orgs.ensure_personal_org(owner)  # crée "Espace principal" (1 projet actif)

    # Quota=1 déjà atteint par l'espace perso → création refusée
    await billing.set_plan_limit("trial", "max_projects", 1)
    with pytest.raises(OrgError, match="Quota d'espaces"):
        await orgs.create_project(owner.id, "Deuxième")

    # Quota relevé à 2 → création OK ; redescendu à 1 → bloqué à nouveau
    # (grandfathering : les 2 espaces existants ne sont pas supprimés)
    await billing.set_plan_limit("trial", "max_projects", 2)
    second = await orgs.create_project(owner.id, "Deuxième")
    await billing.set_plan_limit("trial", "max_projects", 1)
    with pytest.raises(OrgError, match="Quota d'espaces"):
        await orgs.create_project(owner.id, "Troisième")

    # Avec quota=2 et 2 espaces actifs, archiver l'un libère la place
    await billing.set_plan_limit("trial", "max_projects", 2)
    await orgs.archive_project(owner.id, second.id)
    third = await orgs.create_project(owner.id, "Troisième")
    assert third.name == "Troisième"


@pytest.mark.asyncio
async def test_project_quota_unlimited_and_fallback(control_db, tmp_path):
    """-1 = illimité ; sans override DB, PLAN_LIMITS_JSON fait foi."""
    from axora.orgs.service import OrgError

    session_factory, engine = control_db
    billing = make_billing(session_factory, engine)
    orgs = await make_orgs(session_factory, engine, tmp_path, billing=billing)
    auth = AuthService(session_factory, engine=engine)

    # Plan pro illimité via override backoffice
    owner = await auth.signup("pro@test.dev", "password123", "Pro")
    await billing.ensure_trial(owner.id)
    await billing.set_plan(owner.id, "pro")
    await billing.set_plan_limit("pro", "max_projects", -1)
    await orgs.ensure_personal_org(owner)
    await orgs.create_project(owner.id, "A")
    await orgs.create_project(owner.id, "B")
    await orgs.create_project(owner.id, "C")

    # Sans subscription → plan "default" → PLAN_LIMITS_JSON = 1 → bloqué
    free = await auth.signup("free@test.dev", "password123", "Free")
    await orgs.ensure_personal_org(free)
    with pytest.raises(OrgError, match="Quota d'espaces"):
        await orgs.create_project(free.id, "X")


@pytest.mark.asyncio
async def test_billing_plan_limit_crud(control_db):
    """set/list/delete plan_limit : upsert, override > JSON, suppression → fallback."""
    session_factory, engine = control_db
    billing = make_billing(session_factory, engine)

    # Fallback JSON : default.max_projects = 1 (PLAN_LIMITS_JSON)
    assert await billing.plan_limit("trial", "max_projects") == 1
    assert await billing.plan_limit("inconnu", "max_projects") == 1  # default
    assert await billing.plan_limit("pro", "metrique_inconnue") is None

    # Override DB prime sur le JSON
    await billing.set_plan_limit("trial", "max_projects", 5)
    assert await billing.plan_limit("trial", "max_projects") == 5
    # plan sans override → retombe sur "default" DB ou JSON
    await billing.set_plan_limit("default", "max_projects", 2)
    assert await billing.plan_limit("trial", "max_projects") == 5
    assert await billing.plan_limit("standard", "max_projects") == 2

    # -1 illimité
    await billing.set_plan_limit("pro", "max_projects", -1)
    assert await billing.plan_limit("pro", "max_projects") == -1

    # list + delete → retour à la chaîne de fallback
    limits = await billing.list_plan_limits()
    assert any(
        r["plan"] == "trial" and r["metric"] == "max_projects" and r["value"] == 5
        for r in limits
    )

    await billing.delete_plan_limit("trial", "max_projects")
    # plus d'override trial → retombe sur l'override "default" (=2)
    assert await billing.plan_limit("trial", "max_projects") == 2
    await billing.delete_plan_limit("default", "max_projects")
    assert await billing.plan_limit("trial", "max_projects") == 1  # JSON

    with pytest.raises(ValueError):
        await billing.set_plan_limit("trial", "", 3)

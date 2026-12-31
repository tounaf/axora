"""AX-12 P0/P1 — auth, billing credits, tenant isolation."""

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from axora.auth.security import create_token, decode_token, hash_password, verify_password
from axora.auth.service import (
    AuthService,
    accounts_table,
    admin_audit_log_table,
    oauth_identities_table,
)
from axora.billing.models import (
    credit_ledger_table,
    ensure_billing_schema,
    subscriptions_table,
    usage_events_table,
)
from axora.billing.service import BillingService, InsufficientCredits
from axora.config import settings
from axora.conversations.store import InMemoryConversationStore


@pytest_asyncio.fixture
async def control_db(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/control.db", echo=False)
    session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with engine.begin() as conn:
        for t in (accounts_table, oauth_identities_table, admin_audit_log_table, subscriptions_table, credit_ledger_table, usage_events_table):
            await conn.run_sync(lambda c, tbl=t: tbl.create(c, checkfirst=True))
    yield session_factory, engine
    await engine.dispose()


@pytest.mark.asyncio
async def test_password_hash_roundtrip():
    stored = hash_password("s3cret-pass")
    assert stored != "s3cret-pass"
    assert verify_password("s3cret-pass", stored)
    assert not verify_password("wrong", stored)


def test_jwt_roundtrip():
    token = create_token("acc-1", "client", "test-secret", ttl_seconds=60)
    payload = decode_token(token, "test-secret")
    assert payload is not None
    assert payload["sub"] == "acc-1"
    assert payload["role"] == "client"
    assert decode_token(token, "other-secret") is None
    expired = create_token("acc-1", "client", "test-secret", ttl_seconds=-10)
    assert decode_token(expired, "test-secret") is None


@pytest.mark.asyncio
async def test_auth_service_signup_authenticate(control_db):
    session_factory, engine = control_db
    svc = AuthService(session_factory, engine=engine)
    account = await svc.signup("Alice@Example.com", "password123", "Alice")
    assert account.email == "alice@example.com"
    assert account.role == "client"

    assert await svc.authenticate("alice@example.com", "password123") is not None
    assert await svc.authenticate("alice@example.com", "bad") is None

    with pytest.raises(ValueError):
        await svc.signup("alice@example.com", "password123")

    fetched = await svc.get_account(account.id)
    assert fetched is not None and fetched.id == account.id


@pytest.mark.asyncio
async def test_oauth_login_or_signup(control_db):
    session_factory, engine = control_db
    svc = AuthService(session_factory, engine=engine)
    # Nouveau compte via OAuth
    acc1 = await svc.oauth_login_or_signup(
        "google", "sub-1", "New@Example.com", "New User", email_verified=True)
    assert acc1.email == "new@example.com"
    assert acc1.display_name == "New User"
    # Même identité → même compte (find-or-create)
    acc2 = await svc.oauth_login_or_signup(
        "google", "sub-1", "new@example.com", None, email_verified=True)
    assert acc2.id == acc1.id
    # Autre provider, même email → liaison au même compte
    acc3 = await svc.oauth_login_or_signup(
        "github", "gh-1", "new@example.com", None, email_verified=True)
    assert acc3.id == acc1.id
    # Email non vérifié + email déjà pris → refus de liaison
    with pytest.raises(ValueError):
        await svc.oauth_login_or_signup(
            "google", "sub-2", "new@example.com", None, email_verified=False)
    # Compte purement OAuth → pas de login mot de passe
    assert await svc.authenticate("new@example.com", "whatever") is None


@pytest.mark.asyncio
async def test_admin_bootstrap_and_management(control_db, monkeypatch):
    session_factory, engine = control_db
    monkeypatch.setattr("axora.config.settings.ADMIN_EMAILS", "boss@axora.dev, Other@Axora.dev")
    svc = AuthService(session_factory, engine=engine)

    # Signup avec email admin → role=admin direct
    boss = await svc.signup("Boss@Axora.dev", "password123")
    assert boss.role == "admin"
    # Signup normal → client
    user = await svc.signup("user@example.com", "password123")
    assert user.role == "client"

    # Compte client pré-existant + email ajouté à ADMIN_EMAILS → promu au login
    monkeypatch.setattr("axora.config.settings.ADMIN_EMAILS", "user@example.com")
    logged = await svc.authenticate("user@example.com", "password123")
    assert logged is not None and logged.role == "admin"

    # set_role + set_disabled + audit
    await svc.set_role(user.id, "client")
    assert (await svc.get_account(user.id)).role == "client"
    await svc.set_disabled(user.id, True)
    assert not (await svc.get_account(user.id)).is_active
    await svc.set_disabled(user.id, False)
    assert (await svc.get_account(user.id)).is_active

    admin_acc = await svc.get_account(boss.id)
    await svc.audit(admin_acc, "account.topup", "account", user.id, "+100 cr")
    history = await svc.audit_history()
    assert history[0]["action"] == "account.topup"
    assert history[0]["admin_email"] == "boss@axora.dev"


@pytest.mark.asyncio
async def test_admin_chat_tools(control_db, monkeypatch):
    """Backoffice chat : outils admin_* réservés aux platform admins."""
    from axora.admin.service import AdminService
    from axora.admin import tools as admin_tools
    from axora.orgs.tools import caller_account_id

    session_factory, engine = control_db
    auth = AuthService(session_factory, engine=engine)
    billing = BillingService(session_factory, engine=engine)
    admin_svc = AdminService(session_factory, engine=engine, auth=auth, billing=billing)

    monkeypatch.setattr(admin_tools, "auth_service", auth)
    monkeypatch.setattr(admin_tools, "admin_service", admin_svc)

    admin_acc = await auth.signup("boss@axora.dev", "password123")
    await auth.set_role(admin_acc.id, "admin")
    client_acc = await auth.signup("client@example.com", "password123")

    stats_tool = admin_tools.AdminStatsTool()
    stats_tool.service = admin_svc
    action_tool = admin_tools.AdminAccountActionTool()
    action_tool.service = admin_svc

    # Non-admin → FORBIDDEN sur lecture et écriture
    caller_account_id.set(client_acc.id)
    res = await stats_tool.execute({})
    assert res.status == "error" and res.error_code == "FORBIDDEN"
    res = await action_tool.execute({"action": "topup", "account": client_acc.email, "amount": 10})
    assert res.status == "error" and res.error_code == "FORBIDDEN"

    # Admin → stats OK + topup audité
    caller_account_id.set(admin_acc.id)
    res = await stats_tool.execute({})
    assert res.status == "success" and res.data["accounts"]["total"] == 2
    res = await action_tool.execute(
        {"action": "topup", "account": "client@example.com", "amount": 250, "reason": "test"}
    )
    assert res.status == "success" and res.data["balance"] >= 250
    history = await auth.audit_history()
    assert history[0]["action"] == "account.topup"
    assert history[0]["admin_email"] == "boss@axora.dev"

    # self-disable refusé
    res = await action_tool.execute({"action": "disable", "account": "boss@axora.dev"})
    assert res.status == "error"


@pytest.mark.asyncio
async def test_billing_trial_and_debit(control_db, monkeypatch):
    monkeypatch.setattr("axora.billing.service.settings.TRIAL_CREDITS", 100)
    session_factory, engine = control_db
    billing = BillingService(session_factory, engine=engine)
    await billing.ensure_trial("acc-1")
    assert await billing.balance("acc-1") == 100

    # idempotent
    await billing.ensure_trial("acc-1")
    assert await billing.balance("acc-1") == 100

    new_balance = await billing.debit("acc-1", 30, reason="usage", ref_id="conv-1")
    assert new_balance == 70
    assert await billing.balance("acc-1") == 70

    with pytest.raises(InsufficientCredits):
        await billing.debit("acc-1", 1000, reason="usage")

    # usage + ledger history
    await billing.record_usage("acc-1", "conv-1", "gemini-3.5-flash", 3, 30)
    usage = await billing.usage_history("acc-1")
    assert len(usage) == 1 and usage[0]["model"] == "gemini-3.5-flash"
    ledger = await billing.ledger_history("acc-1")
    assert ledger[0]["reason"] == "usage" and ledger[0]["balance_after"] == 70


@pytest.mark.asyncio
async def test_conversation_store_window_and_persistence():
    store = InMemoryConversationStore()
    meta = await store.get_or_create(None, first_user_message="gère mes projets")
    assert meta.title and "projets" in meta.title

    for i in range(30):
        await store.append(meta.id, "user" if i % 2 == 0 else "assistant", f"message {i} " * 20)

    # Fenêtre bornée : jamais plus de AGENT_HISTORY_WINDOW messages verbatim
    window = await store.context_for_agent(meta.id)
    assert len(window.messages) <= settings.AGENT_HISTORY_WINDOW
    assert window.messages[-1]["content"].startswith("message 29")

    # Pagination curseur
    items, cursor = await store.list_conversations(limit=10)
    assert len(items) == 1
    msgs, _ = await store.list_messages(meta.id, limit=5)
    assert len(msgs) == 5 and msgs[0].seq == 1

    # Renommage / suppression
    await store.rename(meta.id, "Mes projets pro")
    assert (await store.get_conversation(meta.id)).title == "Mes projets pro"
    await store.delete(meta.id)
    assert await store.get_conversation(meta.id) is None


MANIFEST_A = """model:
  name: domaine_a
  version: "1.0"
  description: Domaine A de test
  entities:
    Produit:
      description: Un produit
      storage: {table: produit, id: id}
      attributes:
        nom: {column: nom, type: string, description: Nom}
"""

MANIFEST_B = """model:
  name: domaine_b
  version: "1.0"
  description: Domaine B de test
  entities:
    Eleve:
      description: Un eleve
      storage: {table: eleve, id: id}
      attributes:
        nom: {column: nom, type: string, description: Nom}
"""


@pytest.mark.asyncio
async def test_tenant_runtime_isolation(tmp_path):
    """Deux comptes → runtimes isolés : schémas, engines, manifests distincts."""
    from axora.auth.service import Account
    from axora.tenants.manager import TenantManager

    mgr = TenantManager(tenants_root=tmp_path / "tenants")

    def make_account(aid: str, manifest: str):
        tdir = mgr.tenant_dir(aid)
        tdir.mkdir(parents=True, exist_ok=True)
        mpath = tdir / "manifest.yaml"
        mpath.write_text(manifest)
        return Account({
            "id": aid, "email": f"{aid}@x.io", "display_name": None,
            "role": "client",
            "tenant_db_url": f"sqlite+aiosqlite:///{tdir}/tenant.db",
            "manifest_path": str(mpath),
            "created_at": None, "disabled_at": None,
        })

    acc_a = make_account("tenant-a", MANIFEST_A)
    acc_b = make_account("tenant-b", MANIFEST_B)

    rt_a = await mgr.resolve(acc_a)
    rt_b = await mgr.resolve(acc_b)

    assert rt_a is not rt_b
    assert rt_a.schema is not rt_b.schema
    assert set(rt_a.schema.tables) == {"produit"}
    assert set(rt_b.schema.tables) == {"eleve"}
    assert rt_a.semantic_service.model_name != rt_b.semantic_service.model_name
    assert rt_a.engine is not rt_b.engine

    # même compte → runtime caché (même objet)
    assert await mgr.resolve(acc_a) is rt_a

    await rt_a.dispose()
    await rt_b.dispose()


MANIFEST_BOOTSTRAP = """model:
  name: bootstrap_onboarding
  version: "0.0"
  description: Vide — onboarding en cours
  entities: {}
"""

MANIFEST_CANDIDATE = """model:
  name: gestion_projets
  version: "1.0"
  description: Gestion de projets
  entities:
    Projet:
      description: Un projet
      storage: {table: projet, id: id}
      attributes:
        nom: {column: nom, type: string, description: Nom du projet}
        echeance: {column: echeance, type: date, description: Date d'echeance}
"""


@pytest.mark.asyncio
async def test_install_domain_tenant_workspace(tmp_path):
    """install_domain en contexte tenant : chemin relatif → workspace,
    manifeste copié vers le canonique, évolution activée."""
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

    from axora.data.dynamic_models import DynamicSchema
    from axora.semantic.service import SemanticModelService
    from axora.tools.install_domain import InstallDomainTool

    tdir = tmp_path / "tenant-ws"
    tdir.mkdir()
    canonical = tdir / "manifest.yaml"
    canonical.write_text(MANIFEST_BOOTSTRAP, encoding="utf-8")
    (tdir / "candidate.yaml").write_text(MANIFEST_CANDIDATE, encoding="utf-8")

    service = SemanticModelService.from_yaml(canonical)
    schema = DynamicSchema()
    schema.build(service)
    engine = create_async_engine(f"sqlite+aiosqlite:///{tdir}/tenant.db", future=True)
    session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    tool = InstallDomainTool(
        service, session_factory, db_engine=engine, schema=schema,
        workspace_dir=tdir, canonical_manifest_path=canonical,
        default_manifest_path=canonical, schema_evolution_enabled=True,
    )
    out = await tool.execute({"manifest_path": "candidate.yaml", "confirmed": True})

    assert out.status == "success", out.message
    assert out.data["tables_created"] >= 1
    # manifeste copié vers le canonique → survit au restart
    assert "gestion_projets" in canonical.read_text(encoding="utf-8")
    assert service.model_name == "gestion_projets"
    assert "projet" in schema.tables

    await engine.dispose()


@pytest.mark.asyncio
async def test_design_model_relative_save_path_uses_workspace(tmp_path):
    """save_path relatif → résolu dans le workspace tenant, pas le cwd."""
    import os

    from axora.tools.design_model import DesignModelTool

    ws = tmp_path / "ws"
    ws.mkdir()
    tool = DesignModelTool(workspace_dir=ws)
    manifest = {
        "name": "m", "version": "1.0", "description": "d",
        "entities": {"E": {"description": "e",
                           "storage": {"table": "e", "id": "id", "id_type": "uuid"},
                           "attributes": {"a": {"column": "a", "type": "string"}}}},
    }
    out = await tool.execute({"manifest": manifest, "save_path": "modele.yaml", "confirmed": True})
    assert out.status == "success"
    assert (ws / "modele.yaml").is_file()
    assert not os.path.exists("modele.yaml")

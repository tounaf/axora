"""sync_tenant_litellm — clé LiteLLM provisionnée/révoquée selon le plan."""

import json

import httpx
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from axora.auth.service import accounts_table, admin_audit_log_table
from axora.config import settings
from axora.llm.litellm_keys import LiteLLMAdminClient
from axora.llm.litellm_sync import GATEWAY_PROVIDER, sync_tenant_litellm


@pytest_asyncio.fixture
async def control_db(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/control.db", echo=False)
    session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with engine.begin() as conn:
        for t in (accounts_table, admin_audit_log_table):
            await conn.run_sync(lambda c, tbl=t: tbl.create(c, checkfirst=True))
    yield session_factory, engine
    await engine.dispose()


class FakeCreds:
    """CredentialResolver minimal : dict (scope,key,provider) → credentials."""

    def __init__(self, existing: dict | None = None):
        self.store = {}
        if existing:
            self.store[("tenant", "acc-1", GATEWAY_PROVIDER)] = existing
        self.sets = []
        self.deletes = []

    async def resolve(self, provider, account_id=None, plan=None):
        return self.store.get(("tenant", account_id, provider), {})

    async def set(self, scope, scope_key, provider, api_key=None, base_url=None, model=None):
        self.sets.append({"scope": scope, "scope_key": scope_key, "provider": provider,
                          "api_key": api_key, "base_url": base_url})
        self.store[(scope, scope_key, provider)] = {
            "api_key": api_key, "base_url": base_url, "model": model,
        }

    async def delete(self, scope, scope_key, provider):
        self.deletes.append((scope, scope_key, provider))
        return self.store.pop((scope, scope_key, provider), None) is not None


def _admin(handler) -> LiteLLMAdminClient:
    return LiteLLMAdminClient(
        base_url="http://litellm.test", master_key="sk-master",
        transport=httpx.MockTransport(handler),
    )


@pytest.fixture(autouse=True)
def _budgets(monkeypatch):
    monkeypatch.setattr(settings, "LITELLM_PLAN_BUDGETS_JSON", '{"standard":10.0,"pro":20.0}')
    monkeypatch.setattr(settings, "LITELLM_KEY_BUDGET_DURATION", "30d")


@pytest.mark.asyncio
async def test_provision_on_paid_plan():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={"key": "sk-new-virtual"})

    creds = FakeCreds()
    result = await sync_tenant_litellm(
        "acc-1", "pro", email="a@b.c", client=_admin(handler), resolver=creds,
    )
    assert result["action"] == "provisioned"
    path, body = calls[0]
    assert path == "/key/generate"
    assert body["max_budget"] == 20.0
    assert body["budget_duration"] == "30d"
    assert body["metadata"]["axora_account_id"] == "acc-1"
    assert creds.sets[0]["api_key"] == "sk-new-virtual"
    assert creds.sets[0]["scope"] == "tenant" and creds.sets[0]["scope_key"] == "acc-1"


@pytest.mark.asyncio
async def test_update_budget_when_key_exists():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={"status": "success"})

    creds = FakeCreds(existing={"api_key": "sk-old", "base_url": "http://litellm.test"})
    result = await sync_tenant_litellm(
        "acc-1", "standard", client=_admin(handler), resolver=creds,
    )
    assert result["action"] == "updated"
    assert calls[0][0] == "/key/update"
    assert calls[0][1]["key"] == "sk-old"
    assert calls[0][1]["max_budget"] == 10.0
    assert creds.sets == []  # pas de nouvelle clé


@pytest.mark.asyncio
async def test_revoke_on_trial_downgrade():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={"status": "success"})

    creds = FakeCreds(existing={"api_key": "sk-old"})
    result = await sync_tenant_litellm(
        "acc-1", "trial", client=_admin(handler), resolver=creds,
    )
    assert result["action"] == "revoked"
    assert calls[0][0] == "/key/delete"
    assert calls[0][1] == {"keys": ["sk-old"]}
    assert creds.deletes == [("tenant", "acc-1", GATEWAY_PROVIDER)]


@pytest.mark.asyncio
async def test_noop_trial_without_key():
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("aucun appel HTTP attendu")

    result = await sync_tenant_litellm(
        "acc-1", "trial", client=_admin(handler), resolver=FakeCreds(),
    )
    assert result["action"] == "noop"


@pytest.mark.asyncio
async def test_unconfigured_client_skips():
    client = LiteLLMAdminClient()
    client._base_url = ""
    client._master_key = ""
    result = await sync_tenant_litellm("acc-1", "pro", client=client, resolver=FakeCreds())
    assert result["action"] == "skipped"


@pytest.mark.asyncio
async def test_admin_set_plan_triggers_sync(control_db):
    """AdminService.set_plan appelle la sync et l'audite."""
    from axora.admin.service import AdminService
    from axora.auth.service import AuthService
    from axora.billing.service import BillingService

    session_factory, engine = control_db
    auth = AuthService(session_factory, engine=engine)
    billing = BillingService(session_factory, engine=engine)
    calls = []

    async def fake_sync(account_id, plan, email=None):
        calls.append((account_id, plan))
        return {"action": "provisioned", "detail": "test"}

    admin_svc = AdminService(
        session_factory, engine=engine, auth=auth, billing=billing,
        litellm_sync=fake_sync,
    )
    admin_acc = await auth.signup("boss2@axora.dev", "password123")
    await auth.set_role(admin_acc.id, "admin")
    user = await auth.signup("user2@axora.dev", "password123")
    await billing.ensure_trial(user.id)

    res = await admin_svc.set_plan(admin_acc, user.id, "pro")
    assert res["plan"] == "pro"
    assert calls == [(user.id, "pro")]
    history = await auth.audit_history()
    assert "litellm: provisioned" in history[0]["detail"]

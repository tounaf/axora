"""Tests du routage LLM dynamique (par tâche + fallback + credentials)."""

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from axora.agent.decisions import AgentDecision
from axora.llm import router
from axora.llm.credentials import CredentialResolver, llm_credentials_table


@pytest.fixture(autouse=True)
def _clean_routing(monkeypatch):
    monkeypatch.setattr("axora.llm.router.settings.LLM_ROUTING", "")
    yield


@pytest_asyncio.fixture
async def control_db(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/control.db", echo=False)
    session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    yield session_factory, engine
    await engine.dispose()


def _routing(**kw):
    import json
    return json.dumps(kw)


def test_parse_routing_invalid(monkeypatch):
    monkeypatch.setattr("axora.llm.router.settings.LLM_ROUTING", "{not json")
    assert router.parse_routing() == {}
    monkeypatch.setattr("axora.llm.router.settings.LLM_ROUTING", "")
    assert router.parse_routing() == {}


def test_chain_for_task_order_and_dedup(monkeypatch):
    monkeypatch.setattr("axora.llm.router.settings.LLM_ROUTING", _routing(
        default={"provider": "gemini", "model": "m1"},
        by_task={"compaction": {"provider": "groq"}},
        fallback=["openai", "gemini", "mock"],  # gemini dédupé (≠ primary groq? non)
    ))
    chain = router.chain_for_task("compaction")
    providers = [c["provider"] for c in chain]
    assert providers == ["groq", "openai", "gemini", "mock"]

    # chat → default gemini, fallback sans doublon gemini
    chain = router.chain_for_task("chat")
    providers = [c["provider"] for c in chain]
    assert providers[0] == "gemini"
    assert providers.count("gemini") == 1
    assert providers[-1] == "mock"


def test_chain_empty_routing_uses_static_provider(monkeypatch):
    monkeypatch.setattr("axora.llm.router.settings.LLM_PROVIDER", "groq")
    chain = router.chain_for_task("chat")
    assert chain == [{"provider": "groq"}]


class _FakeAdapter:
    """Adaptateur factice : mode 'ok'|'raise'|'degraded'."""
    def __init__(self, mode="ok", name="fake"):
        self.mode = mode
        self._name = name
        self.degraded_calls = 0

    @property
    def provider_name(self):
        return self._name

    @property
    def model_name(self):
        return "fake-model"

    async def decide(self, prompt, tools_schema=None, system_instruction=None):
        if self.mode == "raise":
            raise RuntimeError("provider down")
        if self.mode == "degraded":
            self.degraded_calls += 1
            return AgentDecision(type="final_answer", content="mock-ish")
        return AgentDecision(type="final_answer", content=f"ok:{self._name}")


@pytest.mark.asyncio
async def test_routed_adapter_primary_success(monkeypatch):
    monkeypatch.setattr(router, "build_adapter", lambda route, **kw: _async(_FakeAdapter("ok", route["provider"])))
    adapter = router.RoutedLLMAdapter()
    decision = await adapter.decide("hello")
    assert decision.content == "ok:gemini"
    assert adapter.degraded_calls == 0


async def _async(v):
    return v


@pytest.mark.asyncio
async def test_routed_adapter_fallback_on_raise_and_degraded(monkeypatch):
    modes = {"gemini": "raise", "groq": "degraded", "openai": "ok"}

    async def fake_build(route, **kw):
        return _FakeAdapter(modes.get(route["provider"], "ok"), route["provider"])

    monkeypatch.setattr(router, "build_adapter", fake_build)
    monkeypatch.setattr("axora.llm.router.settings.LLM_ROUTING", _routing(
        default={"provider": "gemini"},
        fallback=["groq", "openai", "mock"],
    ))
    adapter = router.RoutedLLMAdapter()
    decision = await adapter.decide("hello")
    # gemini raise → groq dégradé → openai ok
    assert decision.content == "ok:openai"
    assert adapter.degraded_calls == 1  # un fallback utilisé
    assert adapter.provider_name == "openai"


@pytest.mark.asyncio
async def test_routed_adapter_all_fail_uses_mock(monkeypatch):
    async def fake_build(route, **kw):
        return _FakeAdapter("raise", route["provider"])

    monkeypatch.setattr(router, "build_adapter", fake_build)
    monkeypatch.setattr("axora.llm.router.settings.LLM_ROUTING", _routing(
        default={"provider": "gemini"}, fallback=["mock"],
    ))
    adapter = router.RoutedLLMAdapter()
    decision = await adapter.decide("hello")
    # MockLLMAdapter répond (mode dégradé)
    assert decision is not None
    assert adapter.degraded_calls >= 1


@pytest.mark.asyncio
async def test_credentials_resolver_tenant_plan_env(control_db, monkeypatch):
    session_factory, engine = control_db
    async with engine.begin() as conn:
        await conn.run_sync(lambda c: llm_credentials_table.create(c, checkfirst=True))
    resolver = CredentialResolver(session_factory, engine=engine)

    await resolver.set("plan", "trial", "gemini", model="gemini-lite", api_key="k1")
    await resolver.set("tenant", "acc-1", "gemini", model="gemini-pro", api_key="k2")

    # tenant prime sur plan
    r = await resolver.resolve("gemini", account_id="acc-1", plan="trial")
    assert r["model"] == "gemini-pro" and r["api_key"] == "k2"
    # plan seul
    r = await resolver.resolve("gemini", plan="trial")
    assert r["model"] == "gemini-lite"
    # rien → vide (env prend le relais)
    r = await resolver.resolve("groq", account_id="acc-1", plan="trial")
    assert r == {}

    # list + delete
    creds = await resolver.list()
    assert len(creds) == 2 and all(c["api_key_set"] for c in creds)
    assert await resolver.delete("plan", "trial", "gemini")
    r = await resolver.resolve("gemini", plan="trial")
    assert r == {}

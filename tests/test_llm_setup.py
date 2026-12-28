import stat

import pytest

import axora.main as main
from fastapi.testclient import TestClient

from axora.setup.llm_setup import (
    PROVIDER_SPECS,
    env_updates_for_provider,
    get_provider_spec,
    test_provider_connectivity as check_connectivity,
    upsert_env_values,
)


def test_provider_specs_cover_expected_providers():
    assert set(PROVIDER_SPECS) == {"mock", "groq", "nvidia", "gemini", "openai", "openai-compatible", "ollama"}
    assert PROVIDER_SPECS["mock"].local
    assert PROVIDER_SPECS["groq"].key_required
    assert not PROVIDER_SPECS["ollama"].key_required


def test_get_provider_spec_rejects_unknown():
    with pytest.raises(ValueError, match="inconnu"):
        get_provider_spec("unknown-llm")


def test_env_updates_mock_only_sets_provider():
    updates = env_updates_for_provider(PROVIDER_SPECS["mock"])
    assert updates == {"LLM_PROVIDER": "mock"}


def test_env_updates_groq_writes_provider_keys():
    updates = env_updates_for_provider(
        PROVIDER_SPECS["groq"], api_key="gsk_test", model="llama-test"
    )
    assert updates["LLM_PROVIDER"] == "groq"
    assert updates["GROQ_API_KEY"] == "gsk_test"
    assert updates["GROQ_MODEL"] == "llama-test"
    assert updates["GROQ_BASE_URL"].startswith("https://")
    assert "LLM_API_KEY" not in updates


def test_env_updates_openai_uses_generic_keys():
    updates = env_updates_for_provider(
        PROVIDER_SPECS["openai"], api_key="sk-test", model="gpt-test"
    )
    assert updates["LLM_PROVIDER"] == "openai"
    assert updates["LLM_API_KEY"] == "sk-test"
    assert updates["LLM_MODEL"] == "gpt-test"


def test_env_updates_openai_compatible_writes_custom_endpoint():
    updates = env_updates_for_provider(
        PROVIDER_SPECS["openai-compatible"],
        api_key="sk-or-test",
        model="llama-3.3-70b-instruct:free",
        base_url="https://openrouter.ai/api/v1",
    )
    assert updates["LLM_PROVIDER"] == "openai-compatible"
    assert updates["OPENAI_COMPAT_API_KEY"] == "sk-or-test"
    assert updates["OPENAI_COMPAT_MODEL"] == "llama-3.3-70b-instruct:free"
    assert updates["OPENAI_COMPAT_BASE_URL"] == "https://openrouter.ai/api/v1"


def test_env_updates_openai_compatible_requires_model_and_base_url():
    spec = PROVIDER_SPECS["openai-compatible"]
    with pytest.raises(ValueError, match="modèle"):
        env_updates_for_provider(spec, api_key="k", base_url="https://x.test/v1")
    with pytest.raises(ValueError, match="URL de base"):
        env_updates_for_provider(spec, api_key="k", model="m")


def test_upsert_env_values_preserves_content_and_permissions(tmp_path):
    env_file = tmp_path / "demo.env"
    env_file.write_text(
        "POSTGRES_USER=axora\n"
        "POSTGRES_PASSWORD=secret\n"
        "LLM_PROVIDER=mock\n"
        "# commentaire conservé\n",
        encoding="utf-8",
    )
    env_file.chmod(0o600)

    upsert_env_values(env_file, {"LLM_PROVIDER": "groq", "GROQ_API_KEY": "gsk_x"})

    content = env_file.read_text(encoding="utf-8")
    assert "POSTGRES_PASSWORD=secret" in content
    assert "# commentaire conservé" in content
    assert "LLM_PROVIDER=groq" in content
    assert "GROQ_API_KEY=gsk_x" in content
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600


def test_connectivity_mock_always_ok():
    ok, detail = check_connectivity(PROVIDER_SPECS["mock"])
    assert ok
    assert "démo" in detail


def test_connectivity_remote_requires_key(monkeypatch):
    monkeypatch.delenv("AXORA_LLM_API_KEY", raising=False)
    ok, detail = check_connectivity(PROVIDER_SPECS["groq"])
    assert not ok
    assert "clé" in detail.lower()


def test_connectivity_remote_success(monkeypatch):
    class _Resp:
        status_code = 200

    class _Client:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get(self, url, headers=None):
            assert "Authorization" in headers
            return _Resp()

    monkeypatch.setattr("httpx.Client", _Client)
    ok, _ = check_connectivity(PROVIDER_SPECS["groq"], api_key="gsk_ok")
    assert ok


def test_connectivity_remote_auth_failure(monkeypatch):
    class _Resp:
        status_code = 401

    class _Client:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get(self, url, headers=None):
            return _Resp()

    monkeypatch.setattr("httpx.Client", _Client)
    ok, detail = check_connectivity(PROVIDER_SPECS["nvidia"], api_key="bad")
    assert not ok
    assert "authentification" in detail


def test_connectivity_unreachable(monkeypatch):
    class _Client:
        def __init__(self, *a, **k):
            raise OSError("no route")

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr("httpx.Client", _Client)
    ok, detail = check_connectivity(PROVIDER_SPECS["gemini"], api_key="k")
    assert not ok
    assert "injoignable" in detail


def test_health_components_ready(monkeypatch):
    async def db_ready():
        return True

    async def schema_ok():
        return {"status": "ready", "expected_tables": 5, "missing_tables": []}

    monkeypatch.setattr(main, "_database_is_ready", db_ready)
    monkeypatch.setattr(main, "_schema_status", schema_ok)

    response = TestClient(main.app).get("/health/components")

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "ready"
    assert payload["components"]["api"]["status"] == "ready"
    assert payload["components"]["database"]["status"] == "ready"
    assert payload["components"]["schema"]["status"] == "ready"
    assert payload["components"]["llm"]["provider"] in PROVIDER_SPECS
    assert "key" not in str(payload["components"]["llm"]).lower() or "key_configured" in str(payload)


def test_health_components_degraded_without_database(monkeypatch):
    async def db_down():
        return False

    monkeypatch.setattr(main, "_database_is_ready", db_down)

    response = TestClient(main.app).get("/health/components")

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "degraded"
    assert payload["components"]["database"]["status"] == "unavailable"
    assert payload["components"]["schema"]["status"] == "unavailable"

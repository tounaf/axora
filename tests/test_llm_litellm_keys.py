import json

import httpx
import pytest

from axora.llm.litellm_keys import LiteLLMAdminClient, LiteLLMError


def _client(handler) -> LiteLLMAdminClient:
    return LiteLLMAdminClient(
        base_url="http://litellm.test",
        master_key="sk-master",
        transport=httpx.MockTransport(handler),
    )


@pytest.mark.asyncio
async def test_generate_key_sends_alias_budget_and_metadata():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["auth"] = request.headers.get("authorization")
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json={"key": "sk-virtual-123", "key_alias": "tenant-abc"})

    client = _client(handler)
    data = await client.generate_key(
        alias="tenant-abc", max_budget=20.0, budget_duration="30d",
        models=["gemini-flash-lite"], metadata={"axora_account_id": "abc"},
    )

    assert data["key"] == "sk-virtual-123"
    assert captured["url"] == "http://litellm.test/key/generate"
    assert captured["auth"] == "Bearer sk-master"
    assert captured["body"]["key_alias"] == "tenant-abc"
    assert captured["body"]["max_budget"] == 20.0
    assert captured["body"]["budget_duration"] == "30d"
    assert captured["body"]["models"] == ["gemini-flash-lite"]


@pytest.mark.asyncio
async def test_delete_key_posts_key_list():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json={"status": "success"})

    client = _client(handler)
    assert await client.delete_key("sk-virtual-123") is True
    assert captured["body"] == {"keys": ["sk-virtual-123"]}


@pytest.mark.asyncio
async def test_key_info_uses_query_params_on_get():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["params"] = dict(request.url.params)
        return httpx.Response(200, json={"info": {"spend": 1.23}})

    client = _client(handler)
    data = await client.key_info("sk-virtual-123")
    assert captured["params"] == {"key": "sk-virtual-123"}
    assert data["info"]["spend"] == 1.23


@pytest.mark.asyncio
async def test_http_error_raises_litellm_error():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text="invalid master key")

    client = _client(handler)
    with pytest.raises(LiteLLMError, match="401"):
        await client.generate_key(alias="tenant-x")


@pytest.mark.asyncio
async def test_unconfigured_client_raises():
    # .env peut renseigner les settings — on force l'état non configuré
    client = LiteLLMAdminClient()
    client._base_url = ""
    client._master_key = ""
    assert client.configured is False
    with pytest.raises(LiteLLMError, match="non configuré"):
        await client.generate_key(alias="tenant-x")

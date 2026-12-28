import pytest
from axora.agent.decisions import AgentDecision, ToolCall
from axora.llm.provider import (
    GeminiLLMAdapter,
    GroqLLMAdapter,
    MockLLMAdapter,
    NvidiaLLMAdapter,
    OllamaLLMAdapter,
    OpenAICompatLLMAdapter,
    OpenAILLMAdapter,
    get_llm_adapter,
)


@pytest.mark.asyncio
async def test_mock_llm_adapter_default_response():
    adapter = MockLLMAdapter()
    assert adapter.provider_name == "mock"
    assert adapter.model_name == "mock-agent-v1"

    decision = await adapter.decide("Bonjour, qui êtes-vous ?")
    assert isinstance(decision, AgentDecision)
    assert decision.type in ("call_tool", "final_answer")


@pytest.mark.asyncio
async def test_mock_llm_adapter_keyword_trigger():
    adapter = MockLLMAdapter()
    decision = await adapter.decide("Découvrir les entités du modèle")
    assert isinstance(decision, AgentDecision)
    assert decision.type == "call_tool"
    assert decision.tool_call.name == "discover_model"


@pytest.mark.asyncio
async def test_mock_llm_adapter_predefined_sequence():
    seq = [
        AgentDecision(
            type="call_tool",
            tool_call=ToolCall(name="discover_model", arguments={"concept": "Paroisse"}),
        ),
        AgentDecision(type="final_answer", content="Réponse finale simulée."),
    ]
    adapter = MockLLMAdapter(predefined_responses=seq)

    d1 = await adapter.decide("Etape 1")
    assert d1.type == "call_tool"
    assert d1.tool_call.arguments["concept"] == "Paroisse"

    d2 = await adapter.decide("Etape 2")
    assert d2.type == "final_answer"
    assert d2.content == "Réponse finale simulée."


@pytest.mark.asyncio
async def test_openai_llm_adapter_fallback():
    adapter = OpenAILLMAdapter(api_key="sk-proj-your-api-key-here", model="gpt-4o-mini")
    assert adapter.provider_name == "openai"
    assert adapter.model_name == "gpt-4o-mini"

    decision = await adapter.decide("Lister les membres")
    assert isinstance(decision, AgentDecision)
    assert decision.type in ("call_tool", "final_answer")


@pytest.mark.asyncio
async def test_nvidia_llm_adapter_fallback():
    adapter = NvidiaLLMAdapter(api_key="nvapi-your-key-here", model="meta/llama-3.1-70b-instruct")
    assert adapter.provider_name == "nvidia"
    assert adapter.model_name == "meta/llama-3.1-70b-instruct"

    decision = await adapter.decide("Qui sont les membres ?")
    assert isinstance(decision, AgentDecision)
    assert decision.type in ("call_tool", "final_answer")


@pytest.mark.asyncio
async def test_groq_llm_adapter_fallback():
    adapter = GroqLLMAdapter(api_key="gsk_your_free_groq_api_key_here", model="llama-3.3-70b-versatile")
    assert adapter.provider_name == "groq"
    assert adapter.model_name == "llama-3.3-70b-versatile"

    decision = await adapter.decide("Qui est Rakoto Jean ?")
    assert isinstance(decision, AgentDecision)
    assert decision.type in ("call_tool", "final_answer")


def test_get_llm_adapter_factory():
    mock_adapter = get_llm_adapter("mock")
    assert mock_adapter.provider_name == "mock"

    openai_adapter = get_llm_adapter("openai")
    assert openai_adapter.provider_name == "openai"

    nvidia_adapter = get_llm_adapter("nvidia")
    assert nvidia_adapter.provider_name == "nvidia"

    groq_adapter = get_llm_adapter("groq")
    assert groq_adapter.provider_name == "groq"

    compat_adapter = get_llm_adapter("openai-compatible")
    assert compat_adapter.provider_name == "openai-compatible"


@pytest.mark.asyncio
async def test_openai_compat_adapter_falls_back_without_base_url():
    adapter = OpenAICompatLLMAdapter(api_key="sk-test", model="m", base_url="")
    assert adapter.provider_name == "openai-compatible"
    decision = await adapter.decide("Bonjour")
    assert isinstance(decision, AgentDecision)


@pytest.mark.asyncio
async def test_openai_compat_adapter_uses_custom_endpoint():
    adapter = OpenAICompatLLMAdapter(
        api_key="sk-or-test",
        model="custom-model",
        base_url="https://openrouter.ai/api/v1/",
    )
    assert adapter.provider_name == "openai-compatible"
    assert adapter.model_name == "custom-model"


@pytest.mark.asyncio
async def test_groq_llm_adapter_custom_model():
    adapter = GroqLLMAdapter(api_key="gsk_test", model="groq-custom-model")
    assert adapter.provider_name == "groq"
    assert adapter.model_name == "groq-custom-model"


@pytest.mark.asyncio
async def test_groq_llm_adapter_error_logging(caplog):
    import httpx
    from unittest.mock import MagicMock, patch

    adapter = GroqLLMAdapter(api_key="gsk_valid_key_test", model="invalid-model")

    mock_response = MagicMock()
    mock_response.is_error = True
    mock_response.status_code = 400
    mock_response.text = '{"error": {"message": "Model invalid-model not found"}}'
    mock_response.json.return_value = {"error": {"message": "Model invalid-model not found"}}
    mock_response.raise_for_status.side_effect = httpx.HTTPStatusError("400 Bad Request", request=MagicMock(), response=mock_response)

    with patch("httpx.AsyncClient.post", return_value=mock_response):
        decision = await adapter.decide("Test prompt")
        assert decision is not None
        assert "[GROQ LLM API ERROR] Status: 400" in caplog.text
        assert "Model invalid-model not found" in caplog.text


def test_parse_agent_decision_from_json_direct_tool_call():
    from axora.llm.provider import parse_agent_decision_from_json
    raw_json = "```json\n{\"name\": \"discover_model\", \"arguments\": {\"concept\": \"Association\"}}\n```"
    decision = parse_agent_decision_from_json(raw_json)
    assert decision.type == "call_tool"
    assert decision.tool_call.name == "discover_model"
    assert decision.tool_call.arguments == {"concept": "Association"}


def test_parse_agent_decision_from_json_standard():
    from axora.llm.provider import parse_agent_decision_from_json
    raw_json = "{\"type\": \"final_answer\", \"content\": \"Voici la réponse\"}"
    decision = parse_agent_decision_from_json(raw_json)
    assert decision.type == "final_answer"
    assert decision.content == "Voici la réponse"


@pytest.mark.asyncio
async def test_groq_llm_adapter_native_tool_call():
    import json
    from unittest.mock import MagicMock, patch

    adapter = GroqLLMAdapter(api_key="gsk_valid_key_test", model="llama-3.3-70b-versatile")

    mock_response = MagicMock()
    mock_response.is_error = False
    mock_response.status_code = 200
    mock_response.json.return_value = {
        "choices": [
            {
                "message": {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "query_data",
                                "arguments": "{\"entity\": \"Association\"}"
                            }
                        }
                    ]
                }
            }
        ]
    }

    tools_schema = [
        {
            "type": "function",
            "function": {
                "name": "query_data",
                "description": "Query business data",
                "parameters": {"type": "object", "properties": {"entity": {"type": "string"}}}
            }
        }
    ]

    with patch("httpx.AsyncClient.post", return_value=mock_response) as mock_post:
        decision = await adapter.decide("Lister association", tools_schema=tools_schema)
        assert decision.type == "call_tool"
        assert decision.tool_call.name == "query_data"
        assert decision.tool_call.arguments == {"entity": "Association"}


def test_parse_agent_decision_from_json_nested_json_tool():
    from axora.llm.provider import parse_agent_decision_from_json
    raw_json = "{\"name\": \"json\", \"arguments\": {\"type\": \"call_tool\", \"tool_call\": {\"name\": \"query_data\", \"arguments\": {\"entity\": \"Membre\"}}, \"content\": null}}"
    decision = parse_agent_decision_from_json(raw_json)
    assert decision.type == "call_tool"
    assert decision.tool_call.name == "query_data"
    assert decision.tool_call.arguments == {"entity": "Membre"}


def test_parse_agent_decision_from_json_empty_content_fallback():
    from axora.llm.provider import parse_agent_decision_from_json
    raw_json = "{\"type\": \"final_answer\", \"content\": \"\"}"
    decision = parse_agent_decision_from_json(raw_json)
    assert decision.type == "final_answer"
    assert decision.content == "Traitement effectué."


@pytest.mark.asyncio
async def test_groq_llm_adapter_failed_generation_recovery():
    import httpx
    from unittest.mock import MagicMock, patch

    adapter = GroqLLMAdapter(api_key="gsk_valid_key_test", model="llama-3.3-70b-versatile")

    mock_response = MagicMock()
    mock_response.is_error = True
    mock_response.status_code = 400
    mock_response.json.return_value = {
        "error": {
            "message": "Tool call validation failed",
            "failed_generation": "{\"name\": \"query_data\", \"arguments\": {\"entity\": \"Membre\"}}"
        }
    }
    mock_response.raise_for_status.side_effect = httpx.HTTPStatusError("400 Bad Request", request=MagicMock(), response=mock_response)

    with patch("httpx.AsyncClient.post", return_value=mock_response):
        decision = await adapter.decide("Lister membres")
        assert decision.type == "call_tool"
        assert decision.tool_call.name == "query_data"
        assert decision.tool_call.arguments == {"entity": "Membre"}


def test_parse_agent_decision_from_json_answer_wrapper():
    from axora.llm.provider import parse_agent_decision_from_json
    raw_json = "{\"name\": \"answer\", \"arguments\": {\"type\": \"final_answer\", \"tool_call\": null, \"content\": \"Voici les associations\"}}"
    decision = parse_agent_decision_from_json(raw_json)
    assert decision.type == "final_answer"
    assert decision.content == "Voici les associations"


def test_parse_agent_decision_from_json_malformed_failed_gen():
    from axora.llm.provider import parse_agent_decision_from_json
    raw_str = "{\"name\": \"answer\", \"arguments\": Voici la liste de tous les membres :\n| Nom | Prénom |}"
    decision = parse_agent_decision_from_json(raw_str)
    assert decision.type == "final_answer"
    assert "Voici la liste de tous les membres" in decision.content


def test_parse_agent_decision_tool_name_in_type_with_tool_call():
    from axora.llm.provider import parse_agent_decision_from_json
    raw_json = """{
      "type": "query_data",
      "tool_call": {
        "name": "query_data",
        "arguments": {
          "entity": "Membre",
          "select": ["nom", "prenom"]
        }
      },
      "content": null
    }"""
    decision = parse_agent_decision_from_json(raw_json)
    assert decision.type == "call_tool"
    assert decision.tool_call.name == "query_data"
    assert decision.tool_call.arguments == {"entity": "Membre", "select": ["nom", "prenom"]}


def test_parse_agent_decision_tool_name_in_type_direct_arguments():
    from axora.llm.provider import parse_agent_decision_from_json
    raw_json = """{
      "type": "query_data",
      "arguments": {
        "entity": "Paroisse",
        "limit": 10
      }
    }"""
    decision = parse_agent_decision_from_json(raw_json)
    assert decision.type == "call_tool"
    assert decision.tool_call.name == "query_data"
    assert decision.tool_call.arguments == {"entity": "Paroisse", "limit": 10}


@pytest.mark.asyncio
async def test_gemini_llm_adapter_fallback():
    adapter = GeminiLLMAdapter(api_key="AIzaSy_your_free_key_here", model="gemini-1.5-flash")
    assert adapter.provider_name == "gemini"
    assert adapter.model_name == "gemini-1.5-flash"

    decision = await adapter.decide("Lister les membres")
    assert isinstance(decision, AgentDecision)
    assert decision.type in ("call_tool", "final_answer")


@pytest.mark.asyncio
async def test_gemini_llm_adapter_custom_model():
    adapter = GeminiLLMAdapter(api_key="AIzaSy_custom", model="gemini-2.0-flash")
    assert adapter.provider_name == "gemini"
    assert adapter.model_name == "gemini-2.0-flash"


def test_get_llm_adapter_factory_gemini():
    gemini_adapter = get_llm_adapter("gemini")
    assert gemini_adapter.provider_name == "gemini"

    google_adapter = get_llm_adapter("google")
    assert google_adapter.provider_name == "gemini"


def test_get_llm_adapter_factory_ollama():
    adapter = get_llm_adapter("ollama")
    assert isinstance(adapter, OllamaLLMAdapter)
    assert adapter.provider_name == "ollama"
    assert adapter.model_name == "llama3:latest"


@pytest.mark.asyncio
async def test_ollama_llm_adapter_custom_model():
    adapter = OllamaLLMAdapter(model="llama3:custom", base_url="http://custom:11434/v1")
    assert adapter.provider_name == "ollama"
    assert adapter.model_name == "llama3:custom"
    assert adapter._base_url == "http://custom:11434/v1"


@pytest.mark.asyncio
async def test_ollama_llm_adapter_unreachable_fallback():
    # If the endpoint is completely unreachable, it should safely fall back to MockLLMAdapter
    adapter = OllamaLLMAdapter(base_url="http://127.0.0.1:59999/v1", timeout=0.5)
    decision = await adapter.decide("Lister les membres")
    assert isinstance(decision, AgentDecision)
    assert decision.type in ("call_tool", "final_answer")


@pytest.mark.asyncio
async def test_ollama_llm_adapter_mock_http_tool_call():
    from unittest.mock import MagicMock, patch

    adapter = OllamaLLMAdapter(model="llama3:latest")
    mock_response = MagicMock()
    mock_response.is_error = False
    mock_response.status_code = 200
    mock_response.json.return_value = {
        "choices": [
            {
                "message": {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "query_data",
                                "arguments": '{"entity": "Membre", "limit": 10}',
                            }
                        }
                    ]
                }
            }
        ]
    }

    with patch("httpx.AsyncClient.post", return_value=mock_response):
        decision = await adapter.decide("Donne-moi les membres")
        assert decision.type == "call_tool"
        assert decision.tool_call.name == "query_data"
        assert decision.tool_call.arguments == {"entity": "Membre", "limit": 10}


@pytest.mark.asyncio
async def test_ollama_llm_adapter_mock_http_json_content():
    from unittest.mock import MagicMock, patch

    adapter = OllamaLLMAdapter(model="llama3:latest")
    mock_response = MagicMock()
    mock_response.is_error = False
    mock_response.status_code = 200
    mock_response.json.return_value = {
        "choices": [
            {
                "message": {
                    "content": '{"type": "final_answer", "content": "Voici la réponse d\'Ollama."}'
                }
            }
        ]
    }

    with patch("httpx.AsyncClient.post", return_value=mock_response):
        decision = await adapter.decide("Bonjour")
        assert decision.type == "final_answer"
        assert decision.content == "Voici la réponse d'Ollama."


@pytest.mark.asyncio
async def test_ollama_llm_adapter_error_logging(caplog):
    import httpx
    from unittest.mock import MagicMock, patch

    adapter = OllamaLLMAdapter(model="invalid-model")
    mock_response = MagicMock()
    mock_response.is_error = True
    mock_response.status_code = 404
    mock_response.text = '{"error": "model not found"}'
    mock_response.raise_for_status.side_effect = httpx.HTTPStatusError(
        "404 Not Found", request=MagicMock(), response=mock_response
    )

    with patch("httpx.AsyncClient.post", return_value=mock_response):
        decision = await adapter.decide("Test prompt")
        assert decision is not None
        assert "[OLLAMA LLM API ERROR] Status: 404" in caplog.text


@pytest.mark.asyncio
async def test_ollama_llm_adapter_live_call():
    import httpx

    # Check if Ollama is running live locally
    try:
        async with httpx.AsyncClient(timeout=2.0) as client:
            resp = await client.get("http://localhost:11434/api/tags")
            if resp.status_code != 200:
                pytest.skip("Ollama is not running locally on port 11434")
    except Exception:
        pytest.skip("Ollama is not running locally on port 11434")

    adapter = OllamaLLMAdapter(model="llama3:latest", timeout=30.0)
    decision = await adapter.decide("Dis bonjour en un mot.")
    assert isinstance(decision, AgentDecision)
    assert decision.type in ("final_answer", "call_tool")
    assert decision.content is not None or decision.tool_call is not None

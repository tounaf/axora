from pathlib import Path
import pytest
from axora.agent.context import AgentContext
from axora.agent.decisions import AgentDecision, ToolCall
from axora.agent.loop import run_agent_loop
from axora.agent.runtime import AgentRuntime
from axora.llm.provider import GeminiLLMAdapter, MockLLMAdapter
from axora.semantic.service import SemanticModelService
from axora.tools.discover_model import DiscoverModelTool
from axora.tools.registry import ToolRegistry

YAML_PATH = Path("src/axora/semantic/definitions/gestion_paroissiale.yaml")


@pytest.fixture
def semantic_service():
    return SemanticModelService.from_yaml(YAML_PATH)


@pytest.fixture
def tool_registry(semantic_service):
    registry = ToolRegistry()
    registry.register(DiscoverModelTool(semantic_service))
    return registry


@pytest.mark.asyncio
async def test_agent_loop_final_answer_direct(tool_registry):
    mock_llm = MockLLMAdapter([AgentDecision(type="final_answer", content="Bonjour, que souhaitez-vous savoir ?")])
    response = await run_agent_loop("Bonjour", mock_llm, tool_registry)
    assert response == "Bonjour, que souhaitez-vous savoir ?"


@pytest.mark.asyncio
async def test_agent_loop_ask_user(tool_registry):
    mock_llm = MockLLMAdapter([AgentDecision(type="ask_user", content="De quelle paroisse s'agit-il ?")])
    response = await run_agent_loop("Lister les membres", mock_llm, tool_registry)
    assert response == "De quelle paroisse s'agit-il ?"


@pytest.mark.asyncio
async def test_agent_loop_tool_call_then_final_answer(tool_registry):
    mock_llm = MockLLMAdapter([
        AgentDecision(type="call_tool", tool_call=ToolCall(name="discover_model", arguments={"concept": "Membre"})),
        AgentDecision(type="final_answer", content="J'ai analysé l'entité Membre. Elle contient nom, prenom, adresse."),
    ])
    response = await run_agent_loop("Décrire l'entité Membre", mock_llm, tool_registry)
    assert "J'ai analysé l'entité Membre" in response


@pytest.mark.asyncio
async def test_agent_loop_publishes_safe_progress_for_each_tool(tool_registry):
    mock_llm = MockLLMAdapter([
        AgentDecision(
            type="call_tool",
            tool_call=ToolCall(name="discover_model", arguments={"concept": "Membre"}),
        ),
        AgentDecision(type="final_answer", content="Voici le résultat."),
    ])
    events = []

    response = await run_agent_loop(
        "Décrire l'entité Membre",
        mock_llm,
        tool_registry,
        progress_callback=events.append,
    )

    assert response == "Voici le résultat."
    assert [(event.phase, event.status) for event in events] == [
        ("analysis", "started"),
        ("tool_execution", "started"),
        ("tool_execution", "completed"),
        ("analysis", "started"),
        ("response", "completed"),
    ]
    assert events[1].tool == "discover_model"
    assert all("concept" not in event.model_dump_json() for event in events)


@pytest.mark.asyncio
async def test_agent_loop_max_iterations_exceeded(tool_registry):
    # LLM keeps making tool calls indefinitely
    infinite_calls = [
        AgentDecision(type="call_tool", tool_call=ToolCall(name="discover_model", arguments={"concept": "Membre"}))
        for _ in range(10)
    ]
    mock_llm = MockLLMAdapter(infinite_calls)
    events = []
    response = await run_agent_loop(
        "Test boucle infinie",
        mock_llm,
        tool_registry,
        max_iterations=3,
        progress_callback=events.append,
    )
    assert "n'ai pas pu aboutir" in response
    assert "3 étapes" in response
    assert events[-1].type == "error"


@pytest.mark.asyncio
async def test_agent_loop_flags_degraded_when_provider_falls_back(tool_registry):
    # Gemini adapter with a placeholder key deterministically delegates to Mock.
    degraded_llm = GeminiLLMAdapter(api_key="gsk_placeholder_no_real_key")
    context = AgentContext(user_message="Bonjour")

    await run_agent_loop("Bonjour", degraded_llm, tool_registry, context=context)

    assert degraded_llm.degraded_calls >= 1
    assert context.degraded is True


@pytest.mark.asyncio
async def test_agent_loop_not_degraded_on_healthy_adapter(tool_registry):
    mock_llm = MockLLMAdapter([AgentDecision(type="final_answer", content="Tout va bien.")])
    context = AgentContext(user_message="Bonjour")

    await run_agent_loop("Bonjour", mock_llm, tool_registry, context=context)

    assert context.degraded is False


@pytest.mark.asyncio
async def test_agent_runtime_appends_degraded_notice(tool_registry):
    degraded_llm = GeminiLLMAdapter(api_key="gsk_placeholder_no_real_key")
    runtime = AgentRuntime(tool_registry=tool_registry, llm_adapter=degraded_llm)

    result = await runtime.process_intent_with_context("Bonjour")

    assert result.context.degraded is True
    assert "Mode dégradé" in result.response


@pytest.mark.asyncio
async def test_agent_loop_plan_decision_publishes_steps(tool_registry):
    mock_llm = MockLLMAdapter([
        AgentDecision(
            type="plan",
            steps=["Explorer le modèle métier", "Interroger les données", "Synthétiser la réponse"],
        ),
        AgentDecision(type="final_answer", content="Terminé."),
    ])
    events = []
    context = AgentContext(user_message="Question complexe")

    response = await run_agent_loop(
        "Question complexe", mock_llm, tool_registry,
        context=context, progress_callback=events.append,
    )

    assert response == "Terminé."
    plan_events = [e for e in events if e.phase == "plan"]
    assert len(plan_events) == 1
    assert plan_events[0].steps == [
        "Explorer le modèle métier", "Interroger les données", "Synthétiser la réponse",
    ]
    assert context.plan_steps == plan_events[0].steps


@pytest.mark.asyncio
async def test_agent_loop_plan_from_content_lines(tool_registry):
    mock_llm = MockLLMAdapter([
        AgentDecision(type="plan", content="1. Étape un\n2. Étape deux"),
        AgentDecision(type="final_answer", content="OK."),
    ])
    context = AgentContext(user_message="Test")
    events = []

    await run_agent_loop(
        "Test", mock_llm, tool_registry, context=context, progress_callback=events.append,
    )

    assert context.plan_steps == ["Étape un", "Étape deux"]


def test_context_prompt_includes_plan_and_explored():
    from axora.agent.decisions import ToolCall
    from axora.tools.interface import ToolResult

    context = AgentContext(user_message="Suite ?")
    context.plan_steps = ["Vérifier les membres", "Compter les cotisations"]
    context.append_observation(
        ToolCall(name="discover_model", arguments={"concept": "Membre"}),
        ToolResult(status="success", data={"entities": [{"name": "Membre"}, {"name": "Cotisation"}]}),
    )

    prompt = context.build_prompt()
    assert "=== Current Plan ===" in prompt
    assert "Vérifier les membres" in prompt
    assert "=== Already Explored" in prompt
    assert "Membre" in prompt
    assert "Cotisation" in prompt


def test_parse_plan_decision_from_json():
    from axora.llm.provider import parse_agent_decision_from_json

    decision = parse_agent_decision_from_json(
        '{"type": "plan", "steps": ["a", "b"], "content": null}'
    )
    assert decision.type == "plan"
    assert decision.steps == ["a", "b"]

    decision2 = parse_agent_decision_from_json(
        '{"type": "plan", "content": "1. premier\\n2. second"}'
    )
    assert decision2.type == "plan"
    assert decision2.steps == ["premier", "second"]


@pytest.mark.asyncio
async def test_agent_runtime_process_intent(tool_registry):
    mock_llm = MockLLMAdapter([AgentDecision(type="final_answer", content="Exécution réussie via Runtime.")])
    runtime = AgentRuntime(tool_registry=tool_registry, llm_adapter=mock_llm)

    response = await runtime.process_intent("Test Runtime")
    assert response == "Exécution réussie via Runtime."


# --- AX-05: session memory & conversational context ---

from axora.agent.context import extract_focus_entity, extract_known_entities
from axora.tools.interface import ToolResult


def _ctx_with_query(entity: str = "Membre", count: int = 0) -> AgentContext:
    ctx = AgentContext(user_message="suite")
    ctx.append_observation(
        ToolCall(name="query_data", arguments={"entity": entity, "filters": {"nom": {"eq": "X"}}}),
        ToolResult(status="success", data={"entity": entity, "count": count, "records": []}),
    )
    return ctx


def test_prompt_includes_conversation_context_and_known_entities():
    ctx = AgentContext(
        user_message="et ses cotisations ?",
        context_entity="Membre",
        known_entities=["Membre", "Cotisation"],
    )
    prompt = ctx.build_prompt()
    assert "=== Conversation Context ===" in prompt
    assert "'Membre'" in prompt
    assert "=== Entities Already Discovered in This Conversation ===" in prompt
    assert "Cotisation" in prompt


def test_prompt_flags_empty_queries_as_do_not_retry():
    ctx = _ctx_with_query(count=0)
    prompt = ctx.build_prompt()
    assert "=== Queries Already Tried This Turn ===" in prompt
    assert "EMPTY" in prompt
    assert "Membre" in prompt


def test_prompt_tried_queries_dedupes_identical_calls():
    ctx = _ctx_with_query(count=3)
    ctx.append_observation(
        ToolCall(name="query_data", arguments={"entity": "Membre", "filters": {"nom": {"eq": "X"}}}),
        ToolResult(status="success", data={"entity": "Membre", "count": 3, "records": [{}, {}, {}]}),
    )
    prompt = ctx.build_prompt()
    assert prompt.count("query_data(entity='Membre'") == 1


def test_extract_focus_entity_and_known_entities():
    ctx = _ctx_with_query(entity="Paroisse", count=5)
    ctx.append_observation(
        ToolCall(name="discover_model", arguments={"concept": "Cotisation"}),
        ToolResult(status="success", data={"concept": "Cotisation"}),
    )
    assert extract_focus_entity(ctx) == "Paroisse"
    known = extract_known_entities(ctx)
    assert "Paroisse" in known
    assert "Cotisation" in known


class _RecordingAdapter(MockLLMAdapter):
    def __init__(self, decisions):
        super().__init__(decisions)
        self.prompts: list[str] = []

    async def decide(self, prompt, tools_schema=None, system_instruction=None):
        self.prompts.append(prompt)
        return await super().decide(prompt, tools_schema, system_instruction)


@pytest.mark.asyncio
async def test_runtime_inherit_session_state_for_follow_up(tool_registry):
    adapter = _RecordingAdapter([AgentDecision(type="final_answer", content="ok")])
    runtime = AgentRuntime(tool_registry=tool_registry, llm_adapter=adapter)
    runtime._last_context = _ctx_with_query(entity="Membre", count=2)

    await runtime.process_intent(
        "et combien en a-t-on au total ?",
        inherit_session_state=True,
    )
    assert "Focus entity from the previous exchange: 'Membre'" in adapter.prompts[0]
    assert "Membre" in adapter.prompts[0].split("Entities Already Discovered")[1]


@pytest.mark.asyncio
async def test_runtime_without_inherit_has_no_session_context(tool_registry):
    adapter = _RecordingAdapter([AgentDecision(type="final_answer", content="ok")])
    runtime = AgentRuntime(tool_registry=tool_registry, llm_adapter=adapter)
    runtime._last_context = _ctx_with_query(entity="Membre", count=2)

    await runtime.process_intent("question sans rapport")
    assert "Conversation Context" not in adapter.prompts[0]


# --- Facturation à l'itération (credit_gate) ---


@pytest.mark.asyncio
async def test_credit_gate_called_once_per_llm_iteration(tool_registry):
    mock_llm = MockLLMAdapter([
        AgentDecision(type="call_tool", tool_call=ToolCall(name="discover_model", arguments={"concept": "Membre"})),
        AgentDecision(type="final_answer", content="Terminé."),
    ])
    gate_calls = 0

    async def gate():
        nonlocal gate_calls
        gate_calls += 1
        return None

    response = await run_agent_loop("Test", mock_llm, tool_registry, credit_gate=gate)

    assert response == "Terminé."
    assert gate_calls == 2  # un débit avant chaque appel LLM


@pytest.mark.asyncio
async def test_credit_gate_stops_loop_on_insufficient_credits(tool_registry):
    mock_llm = MockLLMAdapter([
        AgentDecision(type="call_tool", tool_call=ToolCall(name="discover_model", arguments={"concept": "Membre"})),
        AgentDecision(type="final_answer", content="Ne devrait pas être atteint."),
    ])
    gate_calls = 0

    async def gate():
        nonlocal gate_calls
        gate_calls += 1
        if gate_calls == 1:
            return None
        return "Crédits épuisés : rechargez votre compte."

    events = []
    response = await run_agent_loop(
        "Test", mock_llm, tool_registry,
        credit_gate=gate, progress_callback=events.append,
    )

    assert response == "Crédits épuisés : rechargez votre compte."
    assert gate_calls == 2
    # Un seul appel LLM réel : la 2e itération a été bloquée avant decide
    assert mock_llm._call_count == 1
    assert events[-1].phase == "response"
    assert events[-1].status == "completed"


@pytest.mark.asyncio
async def test_credit_gate_none_keeps_legacy_behavior(tool_registry):
    mock_llm = MockLLMAdapter([AgentDecision(type="final_answer", content="OK.")])
    response = await run_agent_loop("Test", mock_llm, tool_registry, credit_gate=None)
    assert response == "OK."

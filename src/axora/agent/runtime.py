from dataclasses import dataclass

from axora.agent.context import (
    AgentContext,
    extract_focus_entity,
    extract_known_entities,
)
from axora.agent.loop import run_agent_loop
from axora.llm.interface import LLMAdapter
from axora.llm.provider import get_llm_adapter
from axora.progress import ProgressCallback
from axora.tools.registry import ToolRegistry


@dataclass(frozen=True)
class AgentRunResult:
    response: str
    context: AgentContext


_DEGRADED_NOTICE = (
    "\n\n> Mode dégradé : le service IA est temporairement indisponible ; "
    "cette réponse peut être approximative."
)


class AgentRuntime:
    """Core Agent Runtime orchestrating LLM adapter, tool registry, and execution loop."""

    def __init__(
        self,
        tool_registry: ToolRegistry,
        llm_adapter: LLMAdapter | None = None,
    ) -> None:
        self._tool_registry = tool_registry
        self._llm_adapter = llm_adapter or get_llm_adapter()
        self._last_context: AgentContext | None = None

    @property
    def tool_registry(self) -> ToolRegistry:
        return self._tool_registry

    @property
    def llm_adapter(self) -> LLMAdapter:
        return self._llm_adapter

    @property
    def last_context(self) -> AgentContext | None:
        return self._last_context

    async def process_intent(
        self,
        user_message: str,
        history: list[dict[str, str]] | None = None,
        max_iterations: int | None = None,
        progress_callback: ProgressCallback | None = None,
        context_entity: str | None = None,
        known_entities: list[str] | None = None,
        inherit_session_state: bool = False,
    ) -> str:
        """Processes a natural language intent through the agent execution loop."""
        result = await self.process_intent_with_context(
            user_message=user_message,
            history=history,
            max_iterations=max_iterations,
            progress_callback=progress_callback,
            context_entity=context_entity,
            known_entities=known_entities,
            inherit_session_state=inherit_session_state,
        )
        return result.response

    async def process_intent_with_context(
        self,
        user_message: str,
        history: list[dict[str, str]] | None = None,
        max_iterations: int | None = None,
        progress_callback: ProgressCallback | None = None,
        context_entity: str | None = None,
        known_entities: list[str] | None = None,
        inherit_session_state: bool = False,
    ) -> AgentRunResult:
        """Processes an intent and returns its request-local context for channel adapters.

        Session memory: callers may pass `context_entity`/`known_entities`
        carried over from previous turns. With `inherit_session_state=True`
        (single-session clients like the CLI), missing values are derived
        from the runtime's last context instead.
        """
        if inherit_session_state and self._last_context is not None:
            if context_entity is None:
                context_entity = extract_focus_entity(self._last_context)
            if known_entities is None:
                known_entities = extract_known_entities(self._last_context)
        ctx = AgentContext(
            user_message=user_message,
            history=history or [],
            context_entity=context_entity,
            known_entities=known_entities or [],
        )
        res = await run_agent_loop(
            user_message=user_message,
            llm_adapter=self._llm_adapter,
            tool_registry=self._tool_registry,
            history=history,
            max_iterations=max_iterations,
            context=ctx,
            progress_callback=progress_callback,
        )
        self._last_context = ctx
        response_text = res + _DEGRADED_NOTICE if ctx.degraded else res
        return AgentRunResult(response=response_text, context=ctx)

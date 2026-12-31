import json
import logging
import re
from collections.abc import Awaitable, Callable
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

logger = logging.getLogger("axora.agent.runtime")

_NUM_PATTERN = re.compile(r"-?\d[\d\s  ]*(?:[.,]\d+)?")


def _parse_number(raw: str) -> float | None:
    """Normalize a possibly formatted number ('5 435 226 006,86', '1,516',
    '1516.5') into a float. Heuristic: the last separator followed by 1-2
    digits and no further separator is the decimal mark; all other
    separators are thousands."""
    s = re.sub(r"[\s  ]", "", raw or "")
    if not s or s in ("-", ".", ","):
        return None
    sign = ""
    if s.startswith("-"):
        sign, s = "-", s[1:]
    best = None
    for i, ch in enumerate(s):
        if ch in ",.":
            tail = s[i + 1:]
            if (
                tail.isdigit()
                and 1 <= len(tail) <= 2
                and not any(c in ",." for c in tail)
            ):
                best = i  # keep scanning: rightmost valid separator wins
    if best is not None:
        int_part = re.sub(r"\D", "", s[:best])
        dec_part = s[best + 1:]
        num = f"{int_part}.{dec_part}" if int_part else f"0.{dec_part}"
    else:
        num = re.sub(r"\D", "", s)
        if not num:
            return None
    try:
        return float(sign + num)
    except ValueError:
        return None


def extract_numbers(text: str) -> set[float]:
    """Extract normalized numeric values from free text."""
    values: set[float] = set()
    for match in _NUM_PATTERN.finditer(text or ""):
        value = _parse_number(match.group(0))
        if value is not None:
            values.add(value)
    return values


def _numbers_match(a: float, b: float) -> bool:
    return abs(a - b) <= max(0.01 * abs(b), 0.5)


def find_unverified_numbers(response: str, context: AgentContext, user_message: str) -> list[float]:
    """Numbers cited in the final answer that appear neither in the tool
    observations nor in the user's own message. Logged as warnings — the
    answer is never blocked (AX-06 self-verification)."""
    known: set[float] = set()
    for obs in context.observations:
        try:
            payload = json.dumps(obs.result.data, default=str, ensure_ascii=False)
        except (TypeError, ValueError):
            payload = str(obs.result.data)
        known |= extract_numbers(payload)
    known |= extract_numbers(user_message)
    for msg in context.history:
        known |= extract_numbers(msg.get("content", ""))

    unmatched = []
    for value in sorted(extract_numbers(response)):
        if any(_numbers_match(value, k) for k in known):
            continue
        unmatched.append(value)
    return unmatched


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
        history_prefix: str | None = None,
        credit_gate: Callable[[], Awaitable[str | None]] | None = None,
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
            history_prefix=history_prefix,
        )
        res = await run_agent_loop(
            user_message=user_message,
            llm_adapter=self._llm_adapter,
            tool_registry=self._tool_registry,
            history=history,
            max_iterations=max_iterations,
            context=ctx,
            progress_callback=progress_callback,
            credit_gate=credit_gate,
        )
        self._last_context = ctx
        unverified = find_unverified_numbers(res, ctx, user_message)
        if unverified:
            logger.warning(
                "[AX-06] Response cites numbers absent from observations: %s "
                "(user_message=%r)",
                unverified[:10],
                user_message[:120],
            )
        response_text = res + _DEGRADED_NOTICE if ctx.degraded else res
        return AgentRunResult(response=response_text, context=ctx)

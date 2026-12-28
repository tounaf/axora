import json
from typing import Any
from pydantic import BaseModel, Field
from axora.agent.decisions import ToolCall
from axora.tools.interface import ToolResult

_MAX_OBSERVATION_PAYLOAD = 12000


class Observation(BaseModel):
    tool_call: ToolCall
    result: ToolResult


class AgentContext(BaseModel):
    user_message: str
    history: list[dict[str, str]] = Field(default_factory=list)
    observations: list[Observation] = Field(default_factory=list)
    degraded: bool = False
    plan_steps: list[str] = Field(default_factory=list)

    def append_observation(self, tool_call: ToolCall, result: ToolResult) -> None:
        self.observations.append(Observation(tool_call=tool_call, result=result))

    def build_prompt(self) -> str:
        prompt_parts = []

        if self.history:
            prompt_parts.append("=== Conversation History ===")
            for msg in self.history:
                role = msg.get("role", "user").capitalize()
                content = msg.get("content", "")
                prompt_parts.append(f"{role}: {content}")
            prompt_parts.append("")

        prompt_parts.append("=== Current User Request ===")
        prompt_parts.append(self.user_message)

        if self.plan_steps:
            prompt_parts.append("\n=== Current Plan ===")
            for idx, step in enumerate(self.plan_steps, 1):
                prompt_parts.append(f"{idx}. {step}")

        explored = self._explored_concepts()
        if explored:
            prompt_parts.append(
                "\n=== Already Explored (do not call discover_model again for these) ==="
            )
            prompt_parts.append(", ".join(explored))

        if self.observations:
            prompt_parts.append("\n=== Tool Execution Observations ===")
            for idx, obs in enumerate(self.observations, 1):
                payload = self._serialize_observation_data(obs.result.data)
                prompt_parts.append(
                    f"[{idx}] Tool: '{obs.tool_call.name}' | Args: {obs.tool_call.arguments}\n"
                    f"    Result Status: {obs.result.status}\n"
                    f"    Data/Payload: {payload}\n"
                    f"    Message: {obs.result.message or 'N/A'}"
                )

        return "\n".join(prompt_parts)

    def _explored_concepts(self) -> list[str]:
        """Concepts/entities already passed to discover_model in this run."""
        concepts: list[str] = []
        for obs in self.observations:
            if obs.tool_call.name != "discover_model":
                continue
            args = obs.tool_call.arguments or {}
            label = args.get("concept") or args.get("entity") or args.get("name")
            if label and label not in concepts:
                concepts.append(str(label))
            if obs.result.status == "success" and isinstance(obs.result.data, dict):
                for key in ("entities", "concepts", "available_concepts"):
                    items = obs.result.data.get(key)
                    if isinstance(items, list):
                        for item in items:
                            name = item.get("name") if isinstance(item, dict) else item
                            if name and str(name) not in concepts:
                                concepts.append(str(name))
        return concepts[:20]

    @staticmethod
    def _serialize_observation_data(data: Any) -> str:
        """Serialize tool data for the prompt, keeping valid JSON by trimming
        large record lists instead of cutting mid-payload."""
        try:
            payload = json.dumps(data, default=str, ensure_ascii=False)
        except (TypeError, ValueError):
            return str(data)[:_MAX_OBSERVATION_PAYLOAD] + "…[tronqué]"
        if len(payload) <= _MAX_OBSERVATION_PAYLOAD:
            return payload

        if isinstance(data, dict) and isinstance(data.get("records"), list):
            records = data["records"]
            for keep in (10, 5, 2, 1):
                if len(records) <= keep:
                    break
                trimmed = {
                    **data,
                    "records": records[:keep],
                    "truncated_records": len(records) - keep,
                }
                payload = json.dumps(trimmed, default=str, ensure_ascii=False)
                if len(payload) <= _MAX_OBSERVATION_PAYLOAD:
                    return payload
        return payload[:_MAX_OBSERVATION_PAYLOAD] + "…[tronqué]"

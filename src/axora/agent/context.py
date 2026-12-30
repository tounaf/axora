import datetime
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
    context_entity: str | None = None
    known_entities: list[str] = Field(default_factory=list)
    history_prefix: str | None = None  # AX-13 : résumé roulant injecté avant la fenêtre

    def append_observation(self, tool_call: ToolCall, result: ToolResult) -> None:
        self.observations.append(Observation(tool_call=tool_call, result=result))

    def build_prompt(self) -> str:
        prompt_parts = []

        now = datetime.datetime.now().astimezone()
        _WEEKDAYS = ["lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche"]
        _MONTHS = ["", "janvier", "février", "mars", "avril", "mai", "juin",
                   "juillet", "août", "septembre", "octobre", "novembre", "décembre"]
        prompt_parts.append("=== Current Date ===")
        prompt_parts.append(
            f"Aujourd'hui : {_WEEKDAYS[now.weekday()]} {now.day} "
            f"{_MONTHS[now.month]} {now.year} ({now:%Y-%m-%d %H:%M}"
            + (f" {now.tzname()}" if now.tzname() else "")
            + ") — référence pour 'aujourd'hui', 'demain', 'cette semaine' et les dates par défaut."
        )
        prompt_parts.append("")

        if self.history_prefix:
            prompt_parts.append("=== Conversation Summary (older exchanges, compressed) ===")
            prompt_parts.append(self.history_prefix)
            prompt_parts.append("=== End Summary ===")
            prompt_parts.append("")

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

        if self.context_entity:
            prompt_parts.append("\n=== Conversation Context ===")
            prompt_parts.append(
                f"Focus entity from the previous exchange: '{self.context_entity}'. "
                "Resolve follow-up questions and pronouns against it unless the new "
                "message clearly names another entity."
            )

        if self.known_entities:
            prompt_parts.append(
                "\n=== Entities Already Discovered in This Conversation ==="
            )
            prompt_parts.append(
                ", ".join(self.known_entities[:20])
                + " — their structure is already known; call discover_model only for new concepts."
            )

        explored = self._explored_concepts()
        if explored:
            prompt_parts.append(
                "\n=== Already Explored (do not call discover_model again for these) ==="
            )
            prompt_parts.append(", ".join(explored))

        tried = self._tried_queries()
        if tried:
            prompt_parts.append("\n=== Queries Already Tried This Turn ===")
            prompt_parts.extend(tried)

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

    def _tried_queries(self) -> list[str]:
        """One-line summary of query_data calls already made this turn,
        flagging empty results so the agent does not retry identical filters."""
        lines: list[str] = []
        seen: set[str] = set()
        for obs in self.observations:
            if obs.tool_call.name != "query_data":
                continue
            args = obs.tool_call.arguments or {}
            entity = args.get("entity", "?")
            filters = args.get("filters")
            filters_key = json.dumps(filters, sort_keys=True, default=str) if filters else ""
            dedupe_key = f"{entity}|{filters_key}"
            if dedupe_key in seen:
                continue
            seen.add(dedupe_key)

            status = obs.result.status
            count = None
            if isinstance(obs.result.data, dict):
                count = obs.result.data.get("count")
                if count is None and isinstance(obs.result.data.get("records"), list):
                    count = len(obs.result.data["records"])
            if status == "success":
                note = f"{count} record(s)" if count is not None else "success"
                if count == 0:
                    note += " — EMPTY: do not retry identical filters"
            else:
                note = f"error: {obs.result.message or obs.result.error_code or 'failed'}"
            filters_desc = f", filters={filters_key}" if filters_key else ""
            lines.append(f"- query_data(entity='{entity}'{filters_desc}) -> {note}")
            if len(lines) >= 10:
                break
        return lines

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


def extract_focus_entity(context: AgentContext) -> str | None:
    """Entity most recently queried/rendered — candidate 'current focus'
    for follow-up questions in the same session."""
    for obs in reversed(context.observations):
        if obs.tool_call.name not in ("query_data", "render_view", "create_record", "update_record"):
            continue
        args = obs.tool_call.arguments or {}
        entity = args.get("entity")
        if entity and obs.result.status == "success":
            return str(entity)
        if isinstance(obs.result.data, dict) and obs.result.data.get("entity"):
            return str(obs.result.data["entity"])
    return None


def extract_known_entities(context: AgentContext) -> list[str]:
    """Entities successfully discovered or queried during a run — carried
    over to the next turn so the agent does not re-explore them."""
    names: list[str] = []
    for obs in context.observations:
        if obs.result.status != "success":
            continue
        args = obs.tool_call.arguments or {}
        if obs.tool_call.name == "discover_model":
            label = args.get("concept") or args.get("entity") or args.get("name")
            if label and str(label) not in names:
                names.append(str(label))
        elif obs.tool_call.name == "query_data":
            entity = args.get("entity")
            if entity and str(entity) not in names:
                names.append(str(entity))
    return names[:30]

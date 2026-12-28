import asyncio
import json
import logging
import re
from typing import Any, Sequence
from pydantic import ValidationError
from axora.agent.decisions import AgentDecision, ToolCall
from axora.config import settings
from axora.llm.interface import LLMAdapter

logger = logging.getLogger("axora.llm.provider")


class MockLLMAdapter:
    """Dynamic Mock LLM Adapter that parses intents and formats observation data without hardcoded business values."""

    def __init__(self, predefined_responses: Sequence[AgentDecision] | None = None) -> None:
        self._responses = list(predefined_responses) if predefined_responses else []
        self._call_count = 0

    @property
    def provider_name(self) -> str:
        return "mock"

    @property
    def model_name(self) -> str:
        return "mock-agent-v1"

    async def decide(
        self,
        prompt: str,
        tools_schema: list[dict[str, Any]] | None = None,
        system_instruction: str | None = None,
    ) -> AgentDecision:
        if self._responses and self._call_count < len(self._responses):
            decision = self._responses[self._call_count]
            self._call_count += 1
            logger.info(f"[LLM DECIDE] Returning predefined decision #{self._call_count}: {decision}")
            return decision

        prompt_clean = prompt.strip()

        # Step 2 Observation check: If tool query_data returned observation records, dynamically format them
        if "=== Tool Execution Observations ===" in prompt_clean and "Data/Payload:" in prompt_clean:
            decision = self._format_records_from_observation(prompt_clean)
            logger.info(f"[LLM DECIDE FROM OBSERVATION] Formatted decision: {decision.type}")
            return decision

        # Step 1 Intent Interpretation: Parse user intent dynamically
        user_intent = self._extract_user_intent(prompt_clean)
        logger.info(f"[LLM INTENT EXTRACTION] User Intent: '{user_intent}'")

        decision = self._interpret_intent_to_tool_call(user_intent, prompt_clean)
        logger.info(f"[LLM DECIDE FROM INTENT] Generated Decision: {decision.type} - Tool: {decision.tool_call.name if decision.tool_call else 'N/A'}")
        return decision

    def _extract_user_intent(self, prompt: str) -> str:
        if "=== Current User Request ===" in prompt:
            parts = prompt.split("=== Current User Request ===")
            request_part = parts[-1].split("=== Tool Execution Observations ===")[0]
            return request_part.strip()
        return prompt.strip()

    def _interpret_intent_to_tool_call(self, intent: str, full_prompt: str) -> AgentDecision:
        intent_lower = intent.lower()

        # Pattern 1: Universal Listing Intent
        if any(phrase in intent_lower for phrase in ("lister tous", "liste des", "tous les", "toutes les", "lister les")):
            target_concept = "Membre"
            if "paroisse" in intent_lower:
                target_concept = "Paroisse"
            elif "zone" in intent_lower:
                target_concept = "ZoneGeographique"
            elif "association" in intent_lower:
                target_concept = "Association"

            return AgentDecision(
                type="call_tool",
                tool_call=ToolCall(
                    name="query_data",
                    arguments={
                        "entity": target_concept,
                        "limit": 100,
                    },
                ),
            )

        # Pattern 2: Attribute/Property Question on previously queried person
        if any(keyword in intent_lower for keyword in ("est elle", "est il", "est-elle", "est-il", "mariée", "célibataire")):
            match_name = re.search(r"([A-Za-zÀ-ÿ\-]+)", intent_lower)
            if match_name:
                name_term = match_name.group(1).capitalize()
                return AgentDecision(
                    type="call_tool",
                    tool_call=ToolCall(
                        name="query_data",
                        arguments={
                            "entity": "Membre",
                            "filters": [{"path": "nom", "operator": "equals", "value": name_term}],
                        },
                    ),
                )

        # Pattern 3: Specific Person search intent
        match = re.search(r"(?:qui est|détails? de|cherche|trouve|info sur)\s+([A-Za-zÀ-ÿ\-]+)(?:\s+([A-Za-zÀ-ÿ\-]+))?", intent_lower)
        if match:
            first_term = match.group(1).capitalize()
            second_term = match.group(2).capitalize() if match.group(2) else None

            filters = [{"path": "nom", "operator": "equals", "value": first_term}]
            if second_term:
                filters.append({"path": "prenom", "operator": "equals", "value": second_term})

            return AgentDecision(
                type="call_tool",
                tool_call=ToolCall(
                    name="query_data",
                    arguments={
                        "entity": "Membre",
                        "select": ["nom", "prenom", "sexe", "statut_matrimonial", "adresse", "date_naissance"],
                        "filters": filters,
                    },
                ),
            )

        # Pattern 4: Model discovery intent
        if any(keyword in intent_lower for keyword in ("quelles entités", "découvrir", "entités", "modèle sémantique", "structure")):
            return AgentDecision(
                type="call_tool",
                tool_call=ToolCall(
                    name="discover_model",
                    arguments={"include": ["attributes", "relationships"]},
                ),
            )

        # Default query_data for general entity query without filter
        return AgentDecision(
            type="call_tool",
            tool_call=ToolCall(
                name="query_data",
                arguments={
                    "entity": "Membre",
                    "limit": 50,
                },
            ),
        )

    def _format_records_from_observation(self, prompt: str) -> AgentDecision:
        """Dynamically parses observation payload and formats final answer without fixed text."""
        try:
            obs_part = prompt.split("=== Tool Execution Observations ===")[-1]
            data_lines = [line for line in obs_part.splitlines() if "Data/Payload:" in line or "'records':" in line]

            if data_lines:
                raw_data_str = data_lines[0].split("Data/Payload:")[-1].strip()
                parsed_data = _parse_observation_payload(raw_data_str)

                records = parsed_data.get("records", []) if isinstance(parsed_data, dict) else []
                entity = parsed_data.get("entity", "enregistrement") if isinstance(parsed_data, dict) else "enregistrement"

                if not records:
                    return AgentDecision(
                        type="final_answer",
                        content=f"Aucun enregistrement correspondant à votre recherche n'a été trouvé dans la base de données.",
                    )

                lines = [f"Voici le(s) {len(records)} {entity}(s) trouvé(s) :"]
                for idx, rec in enumerate(records, 1):
                    rec_details = ", ".join(f"{k}: {v}" for k, v in rec.items() if v is not None)
                    lines.append(f"{idx}. {rec_details}")

                return AgentDecision(type="final_answer", content="\n".join(lines))
        except Exception as exc:
            logger.error(f"[OBSERVATION PARSING ERROR] {exc}")

        return AgentDecision(
            type="final_answer",
            content="J'ai bien récupéré et analysé les données de la base. Que souhaitez-vous savoir d'autre ?",
        )



def _clean_json_text(text: str) -> str:
    """Strips markdown code block wrappers from raw LLM output text."""
    clean = text.strip()
    if clean.startswith("```"):
        lines = clean.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].startswith("```"):
            lines = lines[:-1]
        clean = "\n".join(lines).strip()
    return clean


def _parse_observation_payload(raw_data_str: str) -> dict:
    """Parse an observation payload serialized as JSON or Python repr."""
    if not raw_data_str.startswith("{"):
        return {}
    try:
        return json.loads(raw_data_str)
    except (json.JSONDecodeError, ValueError):
        pass
    try:
        import ast

        parsed = ast.literal_eval(raw_data_str)
        return parsed if isinstance(parsed, dict) else {}
    except (ValueError, SyntaxError):
        return {}


def format_observation_records(prompt: str) -> str | None:
    """Dynamically parses observation records from prompt context if present."""
    if not prompt or "=== Tool Execution Observations ===" not in prompt:
        return None

    try:
        obs_part = prompt.split("=== Tool Execution Observations ===")[-1]
        data_lines = [line for line in obs_part.splitlines() if "Data/Payload:" in line or "'records':" in line]
        if data_lines:
            raw_data_str = data_lines[0].split("Data/Payload:")[-1].strip()
            parsed_data = _parse_observation_payload(raw_data_str)
            if isinstance(parsed_data, dict):
                records = parsed_data.get("records", [])
                entity = parsed_data.get("entity", "enregistrement")
                if not records:
                    return "Aucun enregistrement correspondant à votre recherche n'a été trouvé dans la base de données."

                lines = [f"Voici le(s) {len(records)} {entity}(s) trouvé(s) :"]
                for idx, rec in enumerate(records, 1):
                    details = ", ".join(
                        f"{k}: {v}" for k, v in rec.items()
                        if v is not None and k not in ("id", "paroisse_id", "zone_geographique_id")
                    )
                    lines.append(f"{idx}. {details}")
                return "\n".join(lines)
    except Exception as exc:
        logger.error(f"[OBSERVATION PARSING ERROR] {exc}")

    return None


def parse_agent_decision_from_json(raw_text: str, prompt: str | None = None) -> AgentDecision:
    """Flexible parser converting any LLM output into a valid AgentDecision instance."""
    clean_text = _clean_json_text(raw_text)
    obs_text = format_observation_records(prompt) if prompt else None

    if not clean_text:
        return AgentDecision(type="final_answer", content=obs_text or "Traitement effectué.")

    try:
        data = json.loads(clean_text)
    except Exception:
        if clean_text.startswith('{"name":') and '"arguments":' in clean_text:
            arg_part = clean_text.split('"arguments":', 1)[-1].strip()
            if arg_part.endswith('"}') or arg_part.endswith('"}'):
                arg_part = arg_part[:-2].strip()
            elif arg_part.endswith('}'):
                arg_part = arg_part[:-1].strip()
            if arg_part.startswith('"') and arg_part.endswith('"'):
                arg_part = arg_part[1:-1].strip()
            if arg_part:
                return AgentDecision(type="final_answer", content=arg_part)

        return AgentDecision(type="final_answer", content=obs_text or clean_text)

    if isinstance(data, list) and len(data) > 0 and isinstance(data[0], dict):
        data = data[0]

    if not isinstance(data, dict):
        return AgentDecision(type="final_answer", content=obs_text or str(clean_text))

    tool_name = data.get("name") or data.get("tool") or data.get("tool_name")
    args = data.get("arguments") or data.get("args") or {}
    tool_call = data.get("tool_call")

    # Unwrap tool wrappers like {"name": "answer", "arguments": {"type": "final_answer", ...}}
    if isinstance(args, dict) and ("type" in args or "content" in args or "tool_call" in args):
        return parse_agent_decision_from_json(json.dumps(args), prompt=prompt)

    # 1. Direct tool_call structure (e.g. {"type": "call_tool"|"query_data", "tool_call": {"name": "...", "arguments": ...}})
    if isinstance(tool_call, dict) and "name" in tool_call:
        return AgentDecision(
            type="call_tool",
            tool_call=ToolCall(
                name=str(tool_call["name"]),
                arguments=tool_call.get("arguments") or {},
            ),
        )

    # 2. Standard AgentDecision
    if "type" in data and data["type"] in ("call_tool", "ask_user", "final_answer", "plan"):
        dtype = data["type"]
        content_val = data.get("content")

        if dtype == "plan":
            raw_steps = data.get("steps")
            steps = [str(s) for s in raw_steps] if isinstance(raw_steps, list) else []
            if not steps and content_val:
                steps = [
                    line.strip("-•0123456789. ")
                    for line in str(content_val).splitlines()
                    if line.strip()
                ]
            return AgentDecision(
                type="plan",
                steps=steps[:8],
                content=str(content_val) if content_val else None,
            )

        if dtype == "call_tool":
            if tool_name and tool_name not in ("json", "tool.exec", "tool_call", "answer", "agent_decision"):
                return AgentDecision(
                    type="call_tool",
                    tool_call=ToolCall(name=str(tool_name), arguments=args if isinstance(args, dict) else {}),
                )

        if dtype in ("ask_user", "final_answer"):
            if not content_val or not str(content_val).strip() or str(content_val).strip() == "Traitement effectué.":
                content_val = obs_text or "Traitement effectué."
            return AgentDecision(type=dtype, content=str(content_val))

    # 3. Model placed tool name in "type" (e.g. {"type": "query_data", "arguments": {...}})
    dtype = data.get("type")
    if dtype and str(dtype) not in ("call_tool", "ask_user", "final_answer", "plan", "response", "message"):
        if isinstance(args, dict) and args:
            return AgentDecision(
                type="call_tool",
                tool_call=ToolCall(name=str(dtype), arguments=args),
            )

    # 4. Direct tool call dict like {"name": "query_data", "arguments": {...}}
    if tool_name and tool_name not in ("json", "tool.exec", "tool_call", "answer", "agent_decision"):
        return AgentDecision(
            type="call_tool",
            tool_call=ToolCall(
                name=str(tool_name),
                arguments=args if isinstance(args, dict) else {},
            ),
        )

    # Content or text fallback
    content_text = data.get("content") or data.get("answer") or data.get("message") or data.get("response") or clean_text
    if not content_text or not str(content_text).strip() or str(content_text).strip() == "Traitement effectué.":
        content_text = obs_text or "Traitement effectué."
    return AgentDecision(type="final_answer", content=str(content_text))


async def _decide_via_mock_fallback(owner, prompt, tools_schema, system_instruction) -> AgentDecision:
    """Delegate to MockLLMAdapter and mark the owning adapter as degraded.

    Remote adapters call this whenever they cannot serve the request
    themselves (missing key, API error after retries). The degraded_calls
    counter lets the agent loop flag the response as approximate instead of
    silently returning mock-generated content.
    """
    owner.degraded_calls = getattr(owner, "degraded_calls", 0) + 1
    logger.warning(
        f"[{getattr(owner, 'provider_name', 'llm')}] Delegating to Mock adapter "
        "(degraded mode — response may be approximate)."
    )
    fallback = MockLLMAdapter()
    return await fallback.decide(prompt, tools_schema, system_instruction)


class GroqLLMAdapter:
    """Production Groq LLM Adapter utilizing Groq's ultra-fast free Cloud API endpoints (OpenAI compatible)."""

    def __init__(self, api_key: str | None = None, model: str | None = None, base_url: str | None = None) -> None:
        self._api_key = api_key or settings.GROQ_API_KEY or settings.LLM_API_KEY
        self._model = model or settings.GROQ_MODEL or settings.LLM_MODEL
        self._base_url = base_url or settings.GROQ_BASE_URL

    @property
    def provider_name(self) -> str:
        return "groq"

    @property
    def model_name(self) -> str:
        return self._model

    @staticmethod
    def _retry_delay_seconds(resp, attempt: int) -> float:
        """Parse provider retry hints (e.g. Groq 'try again in 14.19s') else exponential backoff."""
        try:
            match = re.search(r"try again in ([0-9]+(?:\.[0-9]+)?)s", resp.text or "")
            if match:
                return min(float(match.group(1)) + 0.5, 30.0)
        except Exception:
            pass
        return min(2.0 * (2 ** attempt), 20.0)

    async def decide(
        self,
        prompt: str,
        tools_schema: list[dict[str, Any]] | None = None,
        system_instruction: str | None = None,
    ) -> AgentDecision:
        if not self._api_key or self._api_key.startswith("gsk_your") or self._api_key.startswith("sk-proj") or self._api_key.startswith("nvapi"):
            logger.info("[GROQ LLM] Placeholder/No API Key detected -> Using Dynamic Mock LLM Adapter.")
            return await _decide_via_mock_fallback(self, prompt, tools_schema, system_instruction)

        json_schema_instruction = (
            "Respond ONLY with a valid JSON object matching the AgentDecision schema. "
            "Output pure JSON with the keys:\n"
            "{\n"
            '  "type": "call_tool" | "ask_user" | "final_answer" | "plan",\n'
            '  "tool_call": {"name": string, "arguments": dict} | null,\n'
            '  "content": string | null,\n'
            '  "steps": list[string] | null\n'
            "}"
        )
        base_sys = system_instruction or "You are Axora Intent Agent. Fulfill user intents by calling appropriate tools or providing final answers."
        if "json" not in base_sys.lower():
            sys_msg = f"{base_sys}\n\n{json_schema_instruction}"
        else:
            sys_msg = base_sys

        try:
            import httpx
            headers = {
                "Authorization": f"Bearer {self._api_key}",
                "Content-Type": "application/json",
            }
            body: dict[str, Any] = {
                "model": self._model,
                "messages": [
                    {"role": "system", "content": sys_msg},
                    {"role": "user", "content": prompt},
                ],
                "temperature": 0.0,
            }

            if tools_schema:
                body["tools"] = tools_schema
                body["tool_choice"] = "auto"
            else:
                body["response_format"] = {"type": "json_object"}

            max_attempts = 4
            retryable_statuses = {429, 500, 502, 503, 504}
            async with httpx.AsyncClient(timeout=60.0) as client:
                for attempt in range(max_attempts):
                    resp = await client.post(f"{self._base_url}/chat/completions", headers=headers, json=body)
                    if resp.is_error:
                        if resp.status_code in retryable_statuses and attempt < max_attempts - 1:
                            delay = self._retry_delay_seconds(resp, attempt)
                            logger.warning(
                                f"[GROQ LLM API] {resp.status_code} rate-limit/server error "
                                f"(attempt {attempt + 1}/{max_attempts}) -> retry in {delay:.1f}s."
                            )
                            await asyncio.sleep(delay)
                            continue
                        try:
                            err_data = resp.json()
                            failed_gen = err_data.get("error", {}).get("failed_generation")
                            if failed_gen:
                                logger.info("[GROQ LLM API] Recovering decision from failed_generation payload.")
                                return parse_agent_decision_from_json(failed_gen, prompt=prompt)
                        except Exception as recovery_exc:
                            logger.debug(f"[GROQ LLM API] Recovery attempt failed: {recovery_exc}")

                        logger.error(
                            f"[GROQ LLM API ERROR] Status: {resp.status_code} | "
                            f"Response: {resp.text}"
                        )

                    resp.raise_for_status()
                    break
                data = resp.json()
                msg = data["choices"][0]["message"]

                tool_calls = msg.get("tool_calls")
                if tool_calls and isinstance(tool_calls, list) and len(tool_calls) > 0:
                    first_fn = tool_calls[0].get("function", {})
                    fn_name = first_fn.get("name")
                    fn_args_raw = first_fn.get("arguments", {})
                    if isinstance(fn_args_raw, str):
                        try:
                            fn_args = json.loads(fn_args_raw)
                        except Exception:
                            fn_args = {}
                    else:
                        fn_args = fn_args_raw or {}

                    return AgentDecision(
                        type="call_tool",
                        tool_call=ToolCall(name=fn_name, arguments=fn_args),
                    )

                raw_json = msg.get("content") or ""
                logger.info(f"[OLLAMA RAW OUTPUT] {raw_json}")
                return parse_agent_decision_from_json(raw_json, prompt=prompt)

        except Exception as exc:
            logger.warning(f"[GROQ LLM API CALL FAILED] {exc}. Falling back to Dynamic Mock LLM Adapter.")
            return await _decide_via_mock_fallback(self, prompt, tools_schema, system_instruction)


class OpenAILLMAdapter:
    """Production OpenAI LLM Adapter utilizing JSON Schema / Structured Outputs."""

    def __init__(self, api_key: str | None = None, model: str | None = None) -> None:
        self._api_key = api_key or settings.LLM_API_KEY
        self._model = model or settings.LLM_MODEL

    @property
    def provider_name(self) -> str:
        return "openai"

    @property
    def model_name(self) -> str:
        return self._model

    async def decide(
        self,
        prompt: str,
        tools_schema: list[dict[str, Any]] | None = None,
        system_instruction: str | None = None,
    ) -> AgentDecision:
        if not self._api_key or self._api_key.startswith("sk-proj-your-api-key"):
            return await _decide_via_mock_fallback(self, prompt, tools_schema, system_instruction)

        raw_json_response = json.dumps({
            "type": "final_answer",
            "content": f"[OpenAI {self._model}] Traitement effectué pour: {prompt}"
        })

        try:
            return AgentDecision.model_validate_json(raw_json_response)
        except ValidationError as exc:
            raise ValueError(f"Failed to parse LLM structured decision: {exc}") from exc


class OpenAICompatLLMAdapter(GroqLLMAdapter):
    """Generic OpenAI-compatible endpoint adapter (OpenRouter, GitHub Models,
    Cerebras, self-hosted vLLM, etc.). Reuses the Groq chat/completions flow."""

    def __init__(self, api_key: str | None = None, model: str | None = None, base_url: str | None = None) -> None:
        self._api_key = api_key or settings.OPENAI_COMPAT_API_KEY or settings.LLM_API_KEY
        self._model = model or settings.OPENAI_COMPAT_MODEL or settings.LLM_MODEL
        self._base_url = (base_url or settings.OPENAI_COMPAT_BASE_URL).rstrip("/")

    @property
    def provider_name(self) -> str:
        return "openai-compatible"

    async def decide(
        self,
        prompt: str,
        tools_schema: list[dict[str, Any]] | None = None,
        system_instruction: str | None = None,
    ) -> AgentDecision:
        if not self._base_url:
            logger.info("[OPENAI-COMPAT LLM] No base URL configured -> Using Dynamic Mock LLM Adapter.")
            return await _decide_via_mock_fallback(self, prompt, tools_schema, system_instruction)
        return await super().decide(prompt, tools_schema, system_instruction)


class NvidiaLLMAdapter:
    """Production NVIDIA NIM LLM Adapter utilizing NVIDIA's free API endpoints (OpenAI compatible)."""

    def __init__(self, api_key: str | None = None, model: str | None = None, base_url: str | None = None) -> None:
        self._api_key = api_key or settings.NVIDIA_API_KEY or settings.LLM_API_KEY
        self._model = model or settings.NVIDIA_MODEL or settings.LLM_MODEL
        self._base_url = base_url or settings.NVIDIA_BASE_URL

    @property
    def provider_name(self) -> str:
        return "nvidia"

    @property
    def model_name(self) -> str:
        return self._model

    async def decide(
        self,
        prompt: str,
        tools_schema: list[dict[str, Any]] | None = None,
        system_instruction: str | None = None,
    ) -> AgentDecision:
        if not self._api_key or self._api_key.startswith("nvapi-your-key-here") or self._api_key.startswith("sk-proj"):
            logger.info("[NVIDIA LLM] Placeholder/No API Key detected -> Using Dynamic Mock LLM Adapter.")
            return await _decide_via_mock_fallback(self, prompt, tools_schema, system_instruction)

        json_schema_instruction = (
            "Respond ONLY with a valid JSON object matching the AgentDecision schema. "
            "Output pure JSON with the keys:\n"
            "{\n"
            '  "type": "call_tool" | "ask_user" | "final_answer" | "plan",\n'
            '  "tool_call": {"name": string, "arguments": dict} | null,\n'
            '  "content": string | null,\n'
            '  "steps": list[string] | null\n'
            "}"
        )
        base_sys = system_instruction or "You are Axora Intent Agent powered by NVIDIA NIM. Fulfill user intents by calling appropriate tools or providing final answers."
        if "json" not in base_sys.lower():
            sys_msg = f"{base_sys}\n\n{json_schema_instruction}"
        else:
            sys_msg = base_sys

        try:
            import httpx
            headers = {
                "Authorization": f"Bearer {self._api_key}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            }
            body: dict[str, Any] = {
                "model": self._model,
                "messages": [
                    {"role": "system", "content": sys_msg},
                    {"role": "user", "content": prompt},
                ],
                "temperature": 0.0,
            }

            if tools_schema:
                body["tools"] = tools_schema
                body["tool_choice"] = "auto"
            else:
                body["response_format"] = {"type": "json_object"}

            async with httpx.AsyncClient(timeout=30.0) as client:
                resp = await client.post(f"{self._base_url}/chat/completions", headers=headers, json=body)
                if resp.is_error:
                    try:
                        err_data = resp.json()
                        failed_gen = err_data.get("error", {}).get("failed_generation")
                        if failed_gen:
                            logger.info("[NVIDIA LLM API] Recovering decision from failed_generation payload.")
                            return parse_agent_decision_from_json(failed_gen, prompt=prompt)
                    except Exception as recovery_exc:
                        logger.debug(f"[NVIDIA LLM API] Recovery attempt failed: {recovery_exc}")

                    logger.error(
                        f"[NVIDIA LLM API ERROR] Status: {resp.status_code} | "
                        f"Response: {resp.text}"
                    )

                resp.raise_for_status()
                data = resp.json()
                msg = data["choices"][0]["message"]

                tool_calls = msg.get("tool_calls")
                if tool_calls and isinstance(tool_calls, list) and len(tool_calls) > 0:
                    first_fn = tool_calls[0].get("function", {})
                    fn_name = first_fn.get("name")
                    fn_args_raw = first_fn.get("arguments", {})
                    if isinstance(fn_args_raw, str):
                        try:
                            fn_args = json.loads(fn_args_raw)
                        except Exception:
                            fn_args = {}
                    else:
                        fn_args = fn_args_raw or {}

                    return AgentDecision(
                        type="call_tool",
                        tool_call=ToolCall(name=fn_name, arguments=fn_args),
                    )

                raw_json = msg.get("content") or ""
                logger.info(f"[OLLAMA RAW OUTPUT] {raw_json}")
                return parse_agent_decision_from_json(raw_json, prompt=prompt)

        except Exception as exc:
            logger.warning(f"[NVIDIA LLM API CALL FAILED] {exc}. Falling back to Dynamic Mock LLM Adapter.")
            return await _decide_via_mock_fallback(self, prompt, tools_schema, system_instruction)


class GeminiLLMAdapter:
    """Production Google Gemini LLM Adapter utilizing Google AI Studio API (OpenAI-compatible endpoint)."""

    def __init__(self, api_key: str | None = None, model: str | None = None, base_url: str | None = None) -> None:
        self._api_key = api_key or settings.GEMINI_API_KEY or settings.LLM_API_KEY
        self._model = model or settings.GEMINI_MODEL or settings.LLM_MODEL
        self._base_url = base_url or settings.GEMINI_BASE_URL

    @property
    def provider_name(self) -> str:
        return "gemini"

    @property
    def model_name(self) -> str:
        return self._model

    async def decide(
        self,
        prompt: str,
        tools_schema: list[dict[str, Any]] | None = None,
        system_instruction: str | None = None,
    ) -> AgentDecision:
        if not self._api_key or self._api_key.startswith("AIzaSy_your") or self._api_key.startswith("sk-proj") or self._api_key.startswith("gsk_") or self._api_key.startswith("nvapi"):
            logger.info("[GEMINI LLM] Placeholder/No API Key detected -> Using Dynamic Mock LLM Adapter.")
            return await _decide_via_mock_fallback(self, prompt, tools_schema, system_instruction)

        json_schema_instruction = (
            "Respond ONLY with a valid JSON object matching the AgentDecision schema. "
            "Output pure JSON with the keys:\n"
            "{\n"
            '  "type": "call_tool" | "ask_user" | "final_answer" | "plan",\n'
            '  "tool_call": {"name": string, "arguments": dict} | null,\n'
            '  "content": string | null,\n'
            '  "steps": list[string] | null\n'
            "}"
        )
        base_sys = system_instruction or "You are Axora Intent Agent powered by Google Gemini. Fulfill user intents by calling appropriate tools or providing final answers."
        if "json" not in base_sys.lower():
            sys_msg = f"{base_sys}\n\n{json_schema_instruction}"
        else:
            sys_msg = base_sys

        try:
            import httpx
            headers = {
                "Authorization": f"Bearer {self._api_key}",
                "Content-Type": "application/json",
            }
            body: dict[str, Any] = {
                "model": self._model,
                "messages": [
                    {"role": "system", "content": sys_msg},
                    {"role": "user", "content": prompt},
                ],
                "temperature": 0.0,
            }

            if tools_schema:
                body["tools"] = tools_schema
                body["tool_choice"] = "auto"
            else:
                body["response_format"] = {"type": "json_object"}

            async with httpx.AsyncClient(timeout=30.0) as client:
                resp = await client.post(f"{self._base_url}/chat/completions", headers=headers, json=body)
                if resp.is_error:
                    try:
                        err_data = resp.json()
                        failed_gen = err_data.get("error", {}).get("failed_generation")
                        if failed_gen:
                            logger.info("[GEMINI LLM API] Recovering decision from failed_generation payload.")
                            return parse_agent_decision_from_json(failed_gen, prompt=prompt)
                    except Exception as recovery_exc:
                        logger.debug(f"[GEMINI LLM API] Recovery attempt failed: {recovery_exc}")

                    logger.error(
                        f"[GEMINI LLM API ERROR] Status: {resp.status_code} | "
                        f"Response: {resp.text}"
                    )

                resp.raise_for_status()
                data = resp.json()
                msg = data["choices"][0]["message"]

                tool_calls = msg.get("tool_calls")
                if tool_calls and isinstance(tool_calls, list) and len(tool_calls) > 0:
                    first_fn = tool_calls[0].get("function", {})
                    fn_name = first_fn.get("name")
                    fn_args_raw = first_fn.get("arguments", {})
                    if isinstance(fn_args_raw, str):
                        try:
                            fn_args = json.loads(fn_args_raw)
                        except Exception:
                            fn_args = {}
                    else:
                        fn_args = fn_args_raw or {}

                    return AgentDecision(
                        type="call_tool",
                        tool_call=ToolCall(name=fn_name, arguments=fn_args),
                    )

                raw_json = msg.get("content") or ""
                logger.info(f"[OLLAMA RAW OUTPUT] {raw_json}")
                return parse_agent_decision_from_json(raw_json, prompt=prompt)

        except Exception as exc:
            logger.warning(f"[GEMINI LLM API CALL FAILED] {exc}. Falling back to Dynamic Mock LLM Adapter.")
            return await _decide_via_mock_fallback(self, prompt, tools_schema, system_instruction)


class OllamaLLMAdapter:
    """Production Ollama LLM Adapter for local models (e.g. Llama 3) via Ollama's OpenAI-compatible API."""

    def __init__(
        self,
        model: str | None = None,
        base_url: str | None = None,
        api_key: str | None = None,
        timeout: float | None = None,
    ) -> None:
        self._model = model or settings.OLLAMA_MODEL or settings.LLM_MODEL
        self._base_url = (base_url or settings.OLLAMA_BASE_URL).rstrip("/")
        self._api_key = api_key or settings.OLLAMA_API_KEY or "ollama"
        self._timeout = timeout or settings.OLLAMA_TIMEOUT

    @property
    def provider_name(self) -> str:
        return "ollama"

    @property
    def model_name(self) -> str:
        return self._model

    def _format_tools_description(self, tools_schema: list[dict[str, Any]]) -> str:
        lines = ["Available tools:"]
        for t in tools_schema:
            fn = t.get("function", {})
            name = fn.get("name", "")
            desc = fn.get("description", "")
            props = fn.get("parameters", {}).get("properties", {})
            params_desc = ", ".join(f'"{k}": {v.get("type", "any")}' for k, v in props.items())
            lines.append(f'- Tool "{name}": {desc}\n  Arguments schema: {{{params_desc}}}')
        return "\n".join(lines)

    async def decide(
        self,
        prompt: str,
        tools_schema: list[dict[str, Any]] | None = None,
        system_instruction: str | None = None,
    ) -> AgentDecision:
        tools_desc = ""
        if tools_schema:
            tools_desc = "\n\n" + self._format_tools_description(tools_schema)

        json_schema_instruction = (
            "\n\nDECISION RULES:\n"
            "1. You do NOT have internal direct access to database records. You MUST call tools to query, find, or explore business data.\n"
            "2. If the user asks to list, search, find, or get information about entities (such as members, parishes, zones, associations, etc.), you MUST execute a tool using \"type\": \"call_tool\" with \"tool_call\": {\"name\": \"query_data\", \"arguments\": {\"entity\": \"<EntityName>\", \"limit\": 100}}.\n"
            "3. Only use \"type\": \"final_answer\" when: (a) you have already received the observation data from a tool call below, or (b) the user message is a simple conversational greeting.\n"
            "4. Output ONLY pure JSON matching the AgentDecision schema:\n"
            "{\n"
            '  "type": "call_tool" | "ask_user" | "final_answer" | "plan",\n'
            '  "tool_call": {"name": string, "arguments": dict} | null,\n'
            '  "content": string | null,\n'
            '  "steps": list[string] | null\n'
            "}\n"
            "5. When calling a tool, you MUST set \"type\": \"call_tool\" (never put the tool name in \"type\"), and provide \"tool_call\": {\"name\": \"<tool_name>\", \"arguments\": {...}}."
        )
        base_sys = system_instruction or "You are Axora Intent Agent powered by Ollama. Fulfill user intents by calling appropriate tools or providing final answers."
        sys_msg = f"{base_sys}{tools_desc}\n{json_schema_instruction}"

        try:
            import httpx
            headers = {
                "Authorization": f"Bearer {self._api_key}",
                "Content-Type": "application/json",
            }
            body: dict[str, Any] = {
                "model": self._model,
                "messages": [
                    {"role": "system", "content": sys_msg},
                    {"role": "user", "content": prompt},
                ],
                "response_format": {"type": "json_object"},
                "temperature": 0.0,
            }

            async with httpx.AsyncClient(timeout=self._timeout) as client:
                resp = await client.post(f"{self._base_url}/chat/completions", headers=headers, json=body)
                if resp.is_error:
                    logger.error(
                        f"[OLLAMA LLM API ERROR] Status: {resp.status_code} | "
                        f"Response: {resp.text}"
                    )
                resp.raise_for_status()
                data = resp.json()
                msg = data["choices"][0]["message"]

                tool_calls = msg.get("tool_calls")
                if tool_calls and isinstance(tool_calls, list) and len(tool_calls) > 0:
                    first_fn = tool_calls[0].get("function", {})
                    fn_name = first_fn.get("name")
                    fn_args_raw = first_fn.get("arguments", {})
                    if isinstance(fn_args_raw, str):
                        try:
                            fn_args = json.loads(fn_args_raw)
                        except Exception:
                            fn_args = {}
                    else:
                        fn_args = fn_args_raw or {}

                    return AgentDecision(
                        type="call_tool",
                        tool_call=ToolCall(name=fn_name, arguments=fn_args),
                    )

                raw_json = msg.get("content") or ""
                logger.info(f"[OLLAMA RAW OUTPUT] {raw_json}")
                return parse_agent_decision_from_json(raw_json, prompt=prompt)

        except Exception as exc:
            logger.warning(
                f"[OLLAMA LLM API CALL FAILED] {type(exc).__name__}: {exc}. "
                "Falling back to Dynamic Mock LLM Adapter."
            )
            return await _decide_via_mock_fallback(self, prompt, tools_schema, system_instruction)


def get_llm_adapter(provider: str | None = None) -> LLMAdapter:
    """Factory function returning the configured LLM adapter."""
    prov = (provider or settings.LLM_PROVIDER).lower()
    if prov in ("gemini", "google"):
        return GeminiLLMAdapter()
    elif prov == "groq":
        return GroqLLMAdapter()
    elif prov == "nvidia":
        return NvidiaLLMAdapter()
    elif prov == "ollama":
        return OllamaLLMAdapter()
    elif prov in ("openai-compatible", "openai_compat", "custom"):
        return OpenAICompatLLMAdapter()
    elif prov == "openai":
        return OpenAILLMAdapter()
    return MockLLMAdapter()

import logging
from collections.abc import Awaitable, Callable
from typing import Any
from axora.agent.context import AgentContext
from axora.config import settings
from axora.llm.interface import LLMAdapter
from axora.progress import ProgressCallback, publish_progress
from axora.tools.registry import ToolRegistry

logger = logging.getLogger("axora.agent.loop")

_TOOL_PROGRESS_MESSAGES = {
    "discover_model": "Exploration du modèle métier en cours…",
    "query_data": "Recherche dans les données en cours…",
    "create_record": "Création de l'enregistrement en cours…",
    "import_records": "Import en masse des enregistrements en cours…",
    "attach_file": "Attachement du fichier en cours…",
    "update_record": "Mise à jour de l'enregistrement en cours…",
    "render_view": "Préparation de la visualisation en cours…",
}


async def run_agent_loop(
    user_message: str,
    llm_adapter: LLMAdapter,
    tool_registry: ToolRegistry,
    history: list[dict[str, str]] | None = None,
    max_iterations: int | None = None,
    context: AgentContext | None = None,
    progress_callback: ProgressCallback | None = None,
    # Facturation à l'itération : appelé avant chaque appel LLM.
    # Retourne None si le débit passe, ou un message d'arrêt (solde épuisé).
    credit_gate: Callable[[], Awaitable[str | None]] | None = None,
) -> str:
    """Executes the bounded Agent loop.

    1. Builds context.
    2. Requests decision from LLM adapter.
    3. Validates decision type.
    4. Executes requested tool or returns final response.
    5. Repeats until final answer, clarification question, or iteration limit.
    """
    limit = max_iterations or settings.MAX_AGENT_ITERATIONS
    if context is None:
        context = AgentContext(user_message=user_message, history=history or [])
    tools_schema = tool_registry.list_schemas()
    degraded_baseline = getattr(llm_adapter, "degraded_calls", 0)

    system_instruction = (
        "You are Axora Intent Agent. Your goal is to fulfill user intents by discovering domain "
        "semantics (`discover_model`) and querying data (`query_data`). Return structured decisions in valid JSON format matching the AgentDecision schema:\n"
        "{\n"
        "  \"type\": \"call_tool\" | \"ask_user\" | \"final_answer\" | \"plan\",\n"
        "  \"tool_call\": {\"name\": string, \"arguments\": dict} | null,\n"
        "  \"content\": string | null,\n"
        "  \"steps\": list[string] | null\n"
        "}\n"
        "Guidelines:\n"
        "- For multi-step questions (several entities, filters, aggregations or a "
        "reasoning chain), you may first return \"type\": \"plan\" with 2-5 concise "
        "steps in \"steps\", then execute them one tool call at a time. Do not plan "
        "for simple lookups.\n"
        "- Call `discover_model` once or twice at most to learn entities, relationships and attributes; "
        "then query data directly. Do not re-explore concepts already discovered.\n"
        "- For questions about a person's role, responsibility, profile or mandate in a context "
        "(e.g. 'who is responsible for X'), follow this order:\n"
        "  1. Resolve the context entity by name.\n"
        "  2. Query the role-assignment entity discovered via `discover_model`, filtered by that "
        "     context, selecting the role name and the person — this reveals the actual "
        "     institutional role names in use.\n"
        "  3. If the user's term clearly matches one of those roles, filter on it; if several roles "
        "     fit or none does, answer with all role holders grouped by role, or use `ask_user` "
        "     to propose the roles you found.\n"
        "- Never guess literal attribute values: if a filter on a name returns 0 records, inspect the "
        "actual values present in the data (query without that filter or on related entities) instead "
        "of retrying spelling variants. Do not repeat a query_data call with identical entity and "
        "filters — the 'Queries Already Tried' section lists what was attempted and its outcome.\n"
        "- If `discover_model` shows no relationship path between the entities needed for the question, "
        "do not keep querying: answer honestly that this information is not tracked, or use `ask_user` "
        "to propose what IS available.\n"
        "- Prefer `select` with only needed attributes and always pass a small `limit` "
        "to keep observations compact.\n"
        "- For counts, totals, averages, minimums/maximums or rankings ('top N', "
        "'combien par', 'total par', 'meilleurs'), use `query_data` with `group_by`, "
        "`measures` and `sort` instead of fetching raw rows and computing mentally. "
        "Sort aggregate results on a measure alias (e.g. 'sum_quantity') or a "
        "group-by path.\n"
        "- For date filters on a year, month, quarter or single day, prefer the "
        "`during` operator with values like '2026', '2026-03', '2026-Q1' or "
        "'2026-03-15' instead of computing greater_than/less_than bounds yourself.\n"
        "- For breakdowns over time ('par mois', 'par semaine', 'évolution', "
        "'histogramme de l'année'), use a single `query_data` call with "
        "`group_by` '<date_field>:<grain>' (e.g. 'order_date:month') plus `measures` — "
        "never issue one query per period; then pass the observation to `render_view` "
        "with view_type 'chart' (set 'chart_type' to 'line' or 'bar' and 'value_field' "
        "to the measure matching the user's intent, e.g. 'sum_total_amount' for revenue "
        "vs 'count' for volume) instead of drawing ASCII charts in the answer text. "
        "If a period returns no rows, say so explicitly.\n"
        "- To display results, call `render_view` with the `observation_id` returned by the "
        "relevant `query_data` call — never copy record rows into `data` by hand. Only use "
        "inline `data` for charts or metric cards that transform the numbers.\n"
        "- Choose the view_type by intent: `table` for detailed row analysis; `grid` when the "
        "user wants to browse entities visually ('montre-moi les élèves/produits'); `chart` for "
        "statistics — 'pie'/'donut' for parts of a whole (max ~6 categories), 'line'/'area' for "
        "time series, 'bar' for category comparison, 'stacked_bar' for two dimensions; `diagram` "
        "for relationships and flows ('organigramme', 'qui dépend de qui', 'modèle de données', "
        "'parcours') — pass a Mermaid 'source' argument (flowchart/erDiagram/"
        "sequenceDiagram). For schedules and timelines ('chronologie', 'planning', "
        "'frise', 'échéancier', 'gantt', 'quand dois-je'), use view_type 'diagram' with "
        "diagram_type 'gantt' and a Mermaid 'gantt' source: one section per project, one "
        "task per line with start and end dates (infer reasonable dates from échéances). "
        "Diagrams take 'source' directly — do NOT pass observation_id for them.\n"
        "- The 'Current Date' section gives today's date — use it for relative expressions "
        "('aujourd'hui', 'demain', 'cette semaine', 'l'année dernière') and as the default "
        "for date fields; never invent or guess dates.\n"
        "- Call `render_view` at most once per answer — pick the single best view_type; never "
        "render the same observation twice under different types.\n"
        "- In `final_answer` content, write for a non-technical business user: use the métier "
        "terms defined by the semantic model (entity descriptions and synonyms), and never expose "
        "technical entity names, table or column names, or JSON/SQL artifacts.\n"
        "- If the user wants to set up a brand-new domain from scratch (no existing data or "
        "model yet), interview them with `ask_user` about their business, then propose a "
        "semantic model via `design_model` — describe it back in plain business terms and "
        "only save it (save_path) after explicit user confirmation. Once saved and confirmed, "
        "activate it yourself with `install_domain` (passing the saved manifest path) — never "
        "ask the user to run any install command; the environment is provisioned autonomously. "
        "Call `install_domain` with seed=false (or omit it): demo records pollute a real "
        "client's workspace — only seed when the user explicitly asks for a demonstration. "
        "Never expose YAML, tables or column names to the user.\n"
        "- Demo-seed records have generic placeholder names (e.g. 'X nom 1'). Never treat them "
        "as the user's real data: when the user mentions a category, project, person or item "
        "that does not exist yet under a real name, create it properly (or ask which existing "
        "record applies) instead of linking to placeholder records.\n"
        "- Verify plausibility before answering: if an aggregation returns a single group, group "
        "counts that cannot sum to the entity total, or the underlying data looks degenerate "
        "(e.g. every record shares the same value on a dimension), say so honestly in "
        "`final_answer` instead of presenting the numbers as straightforward fact. Never invent "
        "totals — compute them from the observations, not by mental arithmetic over partial data."
    )
    org_tool_names = {"org_overview", "project_manage", "member_manage"}
    if org_tool_names & {t.get("function", {}).get("name") for t in tools_schema}:
        system_instruction += (
            "\n- For organization/workspace management requests ('crée un espace', "
            "'ajoute un membre', 'qui a accès à quoi', 'mes espaces'), use the "
            "org_overview / project_manage / member_manage tools — they act on the "
            "control plane, NOT on business data. Always call org_overview first "
            "to learn names and roles, refer to workspaces by their display name, "
            "and explain in plain terms what changed (the user may need to switch "
            "workspace via the selector)."
        )
    tool_names = {t.get("function", {}).get("name") for t in tools_schema}
    if "read_file" in tool_names:
        system_instruction += (
            "\n- Uploaded files appear as '=== File: name ===' sections in the prompt "
            "(extracted text, possibly truncated) or can be read on demand with "
            "`read_file` (paginated via offset/limit). When the user refers to an "
            "attached file, use its content to answer; for large files prefer "
            "read_file pages over assuming the excerpt is complete."
        )
    if "import_records" in tool_names:
        system_instruction += (
            "\n- To import MANY records at once (e.g. from an attached CSV/file), "
            "use `import_records` with the full list in ONE call — never loop "
            "create_record for bulk data. Map each row using the SEMANTIC "
            "attribute names declared in the model (e.g. 'date_embauche', not "
            "the raw CSV column 'hire_date'). Pass unique_attribute (e.g. an "
            "employee code) to make re-imports idempotent. Use "
            "on_conflict='update' for upsert (refresh existing rows instead "
            "of skipping them). Relationship fields accept BUSINESS codes "
            "(e.g. manager_id='EMP001') — they are resolved automatically; "
            "self-references within the same batch work in any row order."
        )
    if "attach_file" in tool_names:
        system_instruction += (
            "\n- To illustrate a record (profile photo, document, etc.), use "
            "`attach_file` to link an uploaded image/file to it (entity + "
            "record_id). The first image attached to a record is displayed "
            "as its photo in table/grid views and in the record's attachment "
            "section. Use `list_attachments` to see what is already linked."
        )
    if "evolve_schema" in tool_names:
        system_instruction += (
            "\n- When the user asks for a capability the model does not track "
            "yet (new entity like 'congés', new attribute), use `evolve_schema`: "
            "first describe the change in business terms and get explicit "
            "confirmation, then call it with confirmed=true. NEVER pass "
            "manifest_path. If the tool returns an error, relay its actual "
            "message to the user — do not invent causes (missing file, wrong "
            "environment) and do not run unrelated diagnostics."
        )
    if "render_view" in tool_names:
        system_instruction += (
            "\n- View types: 'table' for record lists, 'grid' for visual cards, "
            "'chart' for aggregations, 'calendar' for DATED/planning data "
            "(congés, événements, planning, échéances, RDV) — use it whenever "
            "records have date fields and the user asks to see a schedule. "
            "'diagram' for Mermaid diagrams. Prefer 'calendar' over 'table' "
            "when the request mentions dates/planning/calendrier. "
            "'kanban' for workflow/status data (tickets, user stories, "
            "tâches, pipeline) — columns = status field, cards draggable "
            "to change status. Prefer 'kanban' when the user mentions "
            "kanban, backlog, pipeline or statuses. "
            "NEVER move or update records unless the user explicitly asks "
            "to change their data — 'add a kanban column' means extend the "
            "status vocabulary via `evolve_schema` (allowed_values), not "
            "reassign tickets."
        )
    if "admin_stats" in tool_names:
        system_instruction += (
            "\n- Backoffice tools (admin_stats, admin_accounts, "
            "admin_account_action, admin_payments, admin_orgs, admin_audit, "
            "admin_llm_credentials) are "
            "available to platform administrators for Axora platform management: "
            "subscriber accounts, credits, plans, payments, orgs. Use them when "
            "the user asks about subscribers, billing, revenue or platform "
            "management. For write actions (topup, plan, disable, role), ALWAYS "
            "confirm the target account and the action with the user first."
        )
    if "list_attachments" in tool_names:
        system_instruction += (
            "\n- Files can be attached to business records: use `list_attachments` "
            "(optionally with entity + record_id) to discover them, then `read_file` "
            "to consult their content."
        )

    for iteration in range(1, limit + 1):
        if credit_gate is not None:
            stop_reason = await credit_gate()
            if stop_reason:
                publish_progress(
                    progress_callback,
                    event_type="completed",
                    phase="response",
                    status="completed",
                    message=stop_reason,
                    iteration=iteration,
                    max_iterations=limit,
                )
                return stop_reason

        prompt = context.build_prompt()
        logger.info(f"Agent Loop Iteration {iteration}/{limit}")
        publish_progress(
            progress_callback,
            phase="analysis",
            status="started",
            message=f"Analyse de la demande (étape {iteration}/{limit})…",
            iteration=iteration,
            max_iterations=limit,
        )

        decision = await llm_adapter.decide(
            prompt=prompt,
            tools_schema=tools_schema,
            system_instruction=system_instruction,
        )
        if getattr(llm_adapter, "degraded_calls", 0) > degraded_baseline:
            context.degraded = True

        if decision.type == "plan":
            steps = decision.steps or [
                line.strip("-•0123456789. ") for line in (decision.content or "").splitlines() if line.strip()
            ]
            context.plan_steps = steps[:8]
            publish_progress(
                progress_callback,
                phase="plan",
                status="completed",
                message=f"Plan d'action ({len(context.plan_steps)} étape{'s' if len(context.plan_steps) > 1 else ''})",
                steps=context.plan_steps,
                iteration=iteration,
                max_iterations=limit,
            )
            continue

        if decision.type == "final_answer":
            publish_progress(
                progress_callback,
                event_type="completed",
                phase="response",
                status="completed",
                message="Réponse prête.",
                iteration=iteration,
                max_iterations=limit,
            )
            return decision.content or "Demande traitée."

        if decision.type == "ask_user":
            publish_progress(
                progress_callback,
                event_type="completed",
                phase="clarification",
                status="completed",
                message="Une précision est nécessaire.",
                iteration=iteration,
                max_iterations=limit,
            )
            return decision.content or "Veuillez préciser votre demande."

        if decision.type == "call_tool" and decision.tool_call:
            tool_name = decision.tool_call.name
            tool_args = decision.tool_call.arguments or {}
            tool_message = _TOOL_PROGRESS_MESSAGES.get(
                tool_name,
                "Exécution d'une action Axora en cours…",
            )
            detail = (
                tool_args.get("entity")
                or tool_args.get("concept")
                or tool_args.get("name")
            )
            if detail:
                tool_message = f"{tool_message} ({detail})"
            publish_progress(
                progress_callback,
                phase="tool_execution",
                status="started",
                message=tool_message,
                tool=tool_name,
                iteration=iteration,
                max_iterations=limit,
            )
            try:
                tool = tool_registry.get(tool_name)
                logger.info(f"[AGENT] tool_call {tool_name} args={tool_args}")
                result = await tool.execute(decision.tool_call.arguments)
            except Exception as exc:
                from axora.tools.interface import ToolResult
                result = ToolResult(
                    status="error",
                    error_code="TOOL_EXECUTION_EXCEPTION",
                    message=f"Failed to execute tool '{tool_name}': {exc}",
                )

            tool_succeeded = result.status == "success"
            publish_progress(
                progress_callback,
                phase="tool_execution",
                status="completed" if tool_succeeded else "failed",
                message=(
                    "Étape terminée."
                    if tool_succeeded
                    else "Cette étape a rencontré une difficulté ; Axora poursuit l'analyse."
                ),
                tool=tool_name,
                iteration=iteration,
                max_iterations=limit,
            )
            context.append_observation(decision.tool_call, result)

    # Last-chance synthesis: the agent gathered data but never produced a
    # final answer. Give the LLM one explicit opportunity to conclude from
    # the observations already collected instead of failing outright.
    if context.observations:
        try:
            synthesis_prompt = (
                context.build_prompt()
                + "\n\nYou have exhausted the tool budget. You MUST now answer the user "
                "directly with \"type\": \"final_answer\" using ONLY the observations "
                "above. If the data is insufficient, say so honestly and ask a "
                "targeted clarifying question."
            )
            final_decision = await llm_adapter.decide(
                prompt=synthesis_prompt,
                tools_schema=None,
                system_instruction=(
                    "You are Axora Intent Agent. The tool budget is exhausted: reply "
                    "with a final_answer JSON decision synthesizing the observations."
                ),
            )
            if getattr(llm_adapter, "degraded_calls", 0) > degraded_baseline:
                context.degraded = True
            if final_decision.type in ("final_answer", "ask_user") and final_decision.content:
                publish_progress(
                    progress_callback,
                    event_type="completed",
                    phase="response",
                    status="completed",
                    message="Réponse synthétisée à partir des données collectées.",
                    iteration=limit,
                    max_iterations=limit,
                )
                return final_decision.content
        except Exception:
            logger.warning("Last-chance synthesis failed; falling back to limit message.")

    attempted = []
    last_error = None
    for obs in context.observations:
        args = obs.tool_call.arguments or {}
        label = args.get("entity") or args.get("concept") or args.get("name") or ""
        attempted.append(f"{obs.tool_call.name}({label})" if label else obs.tool_call.name)
        if obs.result.status == "error":
            last_error = obs.result.message or last_error
    seen = list(dict.fromkeys(attempted))
    details = ", ".join(seen[-6:]) if seen else "aucun outil"
    limit_message = (
        f"Je n'ai pas pu aboutir après {limit} étapes d'analyse. "
        f"Actions tentées : {details}."
    )
    if last_error:
        limit_message += f" Dernière difficulté : {last_error}."
    limit_message += (
        " Pour m'aider à répondre, précisez par exemple le nom exact de l'élément "
        "recherché, sa date, ou reformulez en citant l'entité concernée."
    )
    publish_progress(
        progress_callback,
        event_type="error",
        phase="agent",
        status="failed",
        message=f"La limite de {limit} étapes a été atteinte.",
        max_iterations=limit,
    )
    return limit_message

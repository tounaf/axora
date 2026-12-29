import asyncio
import json
import logging
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request, status
from pydantic import BaseModel, Field
from starlette.responses import StreamingResponse

from axora.agent.context import (
    AgentContext,
    extract_focus_entity,
    extract_known_entities,
)
from axora.agent.runtime import AgentRuntime
from axora.auth.deps import current_account
from axora.billing.service import InsufficientCredits, billing_service
from axora.config import settings
from axora.conversations.repository import conversation_repo
from axora.data.dynamic_models import build_dynamic_tables
from axora.llm.provider import get_llm_adapter
from axora.progress import ProgressCallback, ProgressEvent
from axora.semantic.service import SemanticModelService
from axora.tenants.manager import TenantRuntime, tenant_manager
from axora.tools.create_record import CreateRecordTool
from axora.tools.design_model import DesignModelTool
from axora.tools.discover_model import DiscoverModelTool
from axora.tools.evolve_schema import EvolveSchemaTool
from axora.tools.install_domain import InstallDomainTool
from axora.tools.installation_status import InstallationStatusTool
from axora.tools.query_data import QueryDataTool
from axora.tools.render_view import RenderViewTool
from axora.tools.registry import ToolRegistry
from axora.tools.update_record import UpdateRecordTool
from axora.views.registry import ViewRegistry
from axora.views.builders import (
    DynamicTableViewBuilder,
    DynamicChartViewBuilder,
    DynamicMetricCardsBuilder,
    DynamicGridViewBuilder,
    DiagramViewBuilder,
)

router = APIRouter(prefix="/api/v1", tags=["Conversational Agent API"])
logger = logging.getLogger("axora.api")

# ---------------------------------------------------------------------------
# Legacy single-tenant runtime (AUTH_REQUIRED=false : dev, evals, installs
# autonomes). Built lazily — never touched in SaaS mode.
# ---------------------------------------------------------------------------

_legacy_runtime: dict[str, Any] | None = None


def _ensure_legacy() -> dict[str, Any]:
    global _legacy_runtime
    if _legacy_runtime is not None:
        return _legacy_runtime

    logger.info("Axora bootstrap (legacy mono-tenant): loading semantic model.")
    from axora.data.database import AsyncSessionLocal

    YAML_PATH = Path(settings.SEMANTIC_MODEL_PATH)
    semantic_service = SemanticModelService.from_yaml(YAML_PATH)
    build_dynamic_tables(semantic_service)

    view_registry = ViewRegistry()
    view_registry.register(DynamicTableViewBuilder(semantic_service))
    view_registry.register(DynamicChartViewBuilder())
    view_registry.register(DynamicMetricCardsBuilder())
    view_registry.register(DynamicGridViewBuilder(semantic_service))
    view_registry.register(DiagramViewBuilder())

    tool_registry = ToolRegistry()
    tool_registry.register(DiscoverModelTool(semantic_service))
    tool_registry.register(QueryDataTool(semantic_service, AsyncSessionLocal))
    tool_registry.register(CreateRecordTool(semantic_service, AsyncSessionLocal))
    tool_registry.register(UpdateRecordTool(semantic_service, AsyncSessionLocal))
    tool_registry.register(RenderViewTool(view_registry))
    tool_registry.register(DesignModelTool())
    tool_registry.register(EvolveSchemaTool(semantic_service))
    tool_registry.register(InstallDomainTool(semantic_service, AsyncSessionLocal))
    tool_registry.register(InstallationStatusTool())

    agent_runtime = AgentRuntime(tool_registry=tool_registry, llm_adapter=get_llm_adapter())
    _legacy_runtime = {
        "semantic_service": semantic_service,
        "view_registry": view_registry,
        "tool_registry": tool_registry,
        "agent_runtime": agent_runtime,
    }
    logger.info("Axora bootstrap (legacy): ready.")
    return _legacy_runtime


async def _resolve_runtime(request: Request) -> tuple[Any, str | None]:
    """Return (runtime_namespace, owner_id). owner_id None = legacy mode."""
    if not settings.AUTH_REQUIRED:
        return _ensure_legacy(), None
    account = await current_account(request)
    await billing_service.ensure_trial(account.id)
    runtime = await tenant_manager.resolve(account)
    return runtime, account.id


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------


class ChatRequest(BaseModel):
    message: str = Field(..., min_length=1, description="Intent message from user")
    conversation_id: str | None = Field(default=None, description="Optional persistent conversation session UUID")


class ChatResponse(BaseModel):
    conversation_id: str
    response: str
    view: dict[str, Any] | None = None
    status: str = "completed"
    degraded: bool = False


def _extract_view(context: Any, view_registry: ViewRegistry) -> dict[str, Any] | None:
    if not context.observations:
        return None
    for obs in reversed(context.observations):
        if (
            obs.tool_call.name == "render_view"
            and obs.result.status == "success"
            and isinstance(obs.result.data, dict)
        ):
            return obs.result.data
        if (
            obs.tool_call.name == "query_data"
            and obs.result.status == "success"
            and isinstance(obs.result.data, dict)
        ):
            records = obs.result.data.get("records", [])
            if records and view_registry.has("table"):
                return view_registry.build_view("table", obs.result.data).model_dump()
            return None
    return None


async def _process_chat_message(
    request: ChatRequest,
    runtime: Any,
    owner_id: str | None,
    progress_callback: ProgressCallback | None = None,
) -> ChatResponse:
    if isinstance(runtime, TenantRuntime):
        agent_runtime = runtime.agent_runtime
        view_registry = runtime.view_registry
    else:
        agent_runtime = runtime["agent_runtime"]
        view_registry = runtime["view_registry"]

    session = conversation_repo.get_or_create_session(request.conversation_id, owner_id=owner_id)
    history = conversation_repo.get_history_for_agent(session.id, owner_id=owner_id)
    conversation_repo.add_message(session.id, role="user", content=request.message, owner_id=owner_id)

    run_result = await agent_runtime.process_intent_with_context(
        user_message=request.message,
        history=history,
        progress_callback=progress_callback,
        context_entity=session.context_entity,
        known_entities=list(session.known_entities),
    )
    conversation_repo.add_message(session.id, role="assistant", content=run_result.response, owner_id=owner_id)

    focus = extract_focus_entity(run_result.context)
    if focus:
        session.context_entity = focus
    known = extract_known_entities(run_result.context)
    if known:
        merged = list(dict.fromkeys([*session.known_entities, *known]))
        session.known_entities = merged[:30]

    if owner_id:
        try:
            await billing_service.debit(owner_id, settings.CREDITS_PER_MESSAGE, reason="usage", ref_id=session.id)
        except InsufficientCredits:
            pass  # solde contrôlé en amont ; on trace quand même l'usage
        try:
            await billing_service.record_usage(
                account_id=owner_id,
                conversation_id=session.id,
                model=getattr(agent_runtime.llm_adapter, "model_name", None),
                iterations=None,
                credits_charged=settings.CREDITS_PER_MESSAGE,
            )
        except Exception:
            logger.warning("billing: record_usage failed", exc_info=True)

    return ChatResponse(
        conversation_id=session.id,
        response=run_result.response,
        view=_extract_view(run_result.context, view_registry),
        status="completed",
        degraded=run_result.context.degraded,
    )


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@router.post("/chat", response_model=ChatResponse, status_code=status.HTTP_200_OK)
async def process_chat_message(request: ChatRequest, http_request: Request) -> ChatResponse:
    """Processes a natural language intent message through Axora Agent Runtime."""
    try:
        runtime, owner_id = await _resolve_runtime(http_request)
        if owner_id:
            balance = await billing_service.balance(owner_id)
            if balance < settings.CREDITS_PER_MESSAGE:
                raise HTTPException(
                    status_code=402,
                    detail={
                        "code": "INSUFFICIENT_CREDITS",
                        "balance": balance,
                        "required": settings.CREDITS_PER_MESSAGE,
                        "message": "Crédits épuisés — rechargez votre compte pour continuer.",
                    },
                )
        return await _process_chat_message(request, runtime, owner_id)
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Failed to process chat request.")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to process intent: {exc}",
        ) from exc


@router.post("/chat/stream", response_class=StreamingResponse)
async def stream_chat_message(request: ChatRequest, http_request: Request) -> StreamingResponse:
    """Streams safe progress events and the final chat result as server-sent events."""
    runtime, owner_id = await _resolve_runtime(http_request)
    if owner_id:
        balance = await billing_service.balance(owner_id)
        if balance < settings.CREDITS_PER_MESSAGE:
            async def _denied():
                yield f"event: error\ndata: {json.dumps({'message': 'Crédits épuisés — rechargez votre compte.', 'code': 'INSUFFICIENT_CREDITS'})}\n\n"
            return StreamingResponse(_denied(), media_type="text/event-stream")

    async def event_stream():
        event_queue: asyncio.Queue[tuple[str | None, dict[str, Any] | None]] = asyncio.Queue()

        def enqueue_progress(event: ProgressEvent) -> None:
            event_queue.put_nowait((event.type, event.model_dump(mode="json")))

        async def process_request() -> None:
            try:
                result = await _process_chat_message(request, runtime, owner_id, progress_callback=enqueue_progress)
                await event_queue.put(("completed", result.model_dump(mode="json")))
            except Exception:
                logger.exception("Failed to process streamed chat request.")
                await event_queue.put((
                    "error",
                    {"message": "Une erreur est survenue pendant le traitement de la demande."},
                ))
            finally:
                await event_queue.put((None, None))

        processing_task = asyncio.create_task(process_request())
        try:
            while True:
                event_type, payload = await event_queue.get()
                if event_type is None:
                    break
                data = json.dumps(payload, ensure_ascii=False)
                yield f"event: {event_type}\ndata: {data}\n\n"
            await processing_task
        except asyncio.CancelledError:
            processing_task.cancel()
            raise

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


class MessageSchema(BaseModel):
    id: str
    role: str
    content: str
    timestamp: str


class SessionSchema(BaseModel):
    id: str
    messages: list[MessageSchema]
    created_at: str
    updated_at: str


@router.get("/conversations/{conversation_id}", response_model=SessionSchema)
async def get_conversation_session(conversation_id: str, http_request: Request) -> SessionSchema:
    """Retrieves full conversation message history for a session (owner-scoped)."""
    _, owner_id = await _resolve_runtime(http_request)
    session = conversation_repo.get_session(conversation_id, owner_id=owner_id)
    if session is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Conversation introuvable.")
    return SessionSchema(
        id=session.id,
        messages=[MessageSchema(**m.model_dump()) for m in session.messages],
        created_at=session.created_at,
        updated_at=session.updated_at,
    )


@router.get("/model/overview")
async def get_model_overview(http_request: Request):
    """Retrieves overview of entities and synonyms defined in the semantic model."""
    runtime, _ = await _resolve_runtime(http_request)
    semantic_service = runtime.semantic_service if isinstance(runtime, TenantRuntime) else runtime["semantic_service"]
    overview = semantic_service.get_entities_overview()
    return {
        "model_name": semantic_service.model_name,
        "version": semantic_service.version,
        "entities": [e.model_dump() for e in overview],
    }


@router.get("/tools")
async def list_registered_tools(http_request: Request):
    """Lists registered tools and their parameters schemas."""
    runtime, _ = await _resolve_runtime(http_request)
    tool_registry = runtime.tool_registry if isinstance(runtime, TenantRuntime) else runtime["tool_registry"]
    return {
        "tools": tool_registry.list_schemas()
    }


@router.get("/views/types")
async def list_view_types(http_request: Request):
    """Lists registered extensible view types."""
    runtime, _ = await _resolve_runtime(http_request)
    view_registry = runtime.view_registry if isinstance(runtime, TenantRuntime) else runtime["view_registry"]
    return {
        "view_types": view_registry.list_types()
    }

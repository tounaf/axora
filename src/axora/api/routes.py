import asyncio
import csv
import datetime
import io
import json
import logging
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, File, HTTPException, Request, UploadFile, status
from fastapi.responses import Response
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
from axora.conversations.compaction import schedule_compaction
from axora.conversations.store import InMemoryConversationStore
from axora.data.dynamic_models import build_dynamic_tables
from axora.files.service import FileError, FileNotFound, FileQuotaExceeded, FileTooLarge
from axora.llm.router import get_llm_adapter_routed
from axora.progress import ProgressCallback, ProgressEvent
from axora.orgs.service import OrgError, ProjectAccessDenied, org_service
from axora.orgs.tools import caller_account_id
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
    DynamicCalendarViewBuilder,
    DynamicKanbanViewBuilder,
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
    view_registry.register(DynamicCalendarViewBuilder(semantic_service))
    view_registry.register(DynamicKanbanViewBuilder(semantic_service))
    view_registry.register(DiagramViewBuilder())

    tool_registry = ToolRegistry()
    tool_registry.register(DiscoverModelTool(semantic_service))
    tool_registry.register(QueryDataTool(semantic_service, AsyncSessionLocal))
    tool_registry.register(CreateRecordTool(semantic_service, AsyncSessionLocal))
    tool_registry.register(UpdateRecordTool(semantic_service, AsyncSessionLocal))
    from axora.tools.import_records import ImportRecordsTool
    tool_registry.register(ImportRecordsTool(semantic_service, AsyncSessionLocal))
    tool_registry.register(RenderViewTool(view_registry))
    tool_registry.register(DesignModelTool())
    tool_registry.register(EvolveSchemaTool(semantic_service))
    tool_registry.register(InstallDomainTool(semantic_service, AsyncSessionLocal))
    tool_registry.register(InstallationStatusTool())

    agent_runtime = AgentRuntime(tool_registry=tool_registry, llm_adapter=get_llm_adapter_routed())
    _legacy_runtime = {
        "semantic_service": semantic_service,
        "view_registry": view_registry,
        "tool_registry": tool_registry,
        "agent_runtime": agent_runtime,
        "conversation_store": InMemoryConversationStore(),
        "session_factory": AsyncSessionLocal,
        "file_service": None,
    }
    logger.info("Axora bootstrap (legacy): ready.")
    return _legacy_runtime


async def _resolve_runtime(request: Request, project_id: str | None = None) -> tuple[Any, str | None]:
    """Return (runtime_namespace, owner_id). owner_id None = legacy mode.

    AX-14: in SaaS mode the account's org is ensured (personal org for
    solos), then the requested project — or the default one — is resolved
    with its effective role. Viewers get a runtime without write tools.
    """
    if not settings.AUTH_REQUIRED:
        return _ensure_legacy(), None
    account = await current_account(request)
    caller_account_id.set(account.id)
    await billing_service.ensure_trial(account.id)
    try:
        ctx = await org_service.ensure_personal_org(account)
        if project_id and (ctx.project is None or project_id != ctx.project.id):
            project, role = await org_service.resolve_project(account.id, project_id)
        elif ctx.project is not None:
            project, role = ctx.project, ctx.project_role
        else:
            project, role = await org_service.resolve_project(account.id, None)
    except ProjectAccessDenied as e:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e))
    runtime = await tenant_manager.resolve_project(project, account.id, role)
    return runtime, account.id


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------


class ChatRequest(BaseModel):
    message: str = Field(..., min_length=1, description="Intent message from user")
    conversation_id: str | None = Field(default=None, description="Optional persistent conversation session UUID")
    project_id: str | None = Field(default=None, description="AX-14: target workspace (default = first project)")
    file_ids: list[str] = Field(default_factory=list, description="AX-15: ids of files uploaded to this workspace")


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


def _store_of(runtime: Any) -> Any:
    return runtime.conversation_store if isinstance(runtime, TenantRuntime) else runtime["conversation_store"]


def _file_service_of(runtime: Any) -> Any:
    """AX-15: file service is SaaS-only (per-project DB). Legacy → None."""
    if isinstance(runtime, TenantRuntime):
        return getattr(runtime, "file_service", None)
    return runtime.get("file_service")


def _compact_view_for_storage(view: dict[str, Any] | None) -> tuple[str | None, dict[str, Any] | None]:
    """Reduce a rendered view payload to compact storable data (AX-13 H3)."""
    if not view or not isinstance(view, dict):
        return None, None
    view_type = view.get("view_type")
    data = view.get("data")
    if not view_type or not isinstance(data, dict):
        return None, None
    # Cap oversized collections — the view replays from data, not pixels.
    if view_type == "table" and isinstance(data.get("rows"), list):
        data = {**data, "rows": data["rows"][:100]}
    elif view_type == "grid" and isinstance(data.get("cards"), list):
        data = {**data, "cards": data["cards"][:50]}
    stored = {"title": view.get("title"), "data": data}
    try:
        if len(json.dumps(stored, default=str, ensure_ascii=False)) > settings.VIEW_DATA_MAX_BYTES:
            return view_type, None
    except (TypeError, ValueError):
        return view_type, None
    return view_type, stored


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
    store = _store_of(runtime)

    meta = await store.get_or_create(request.conversation_id, first_user_message=request.message)
    window = await store.context_for_agent(meta.id)

    # AX-15: resolve attachments — extracted text is injected into the
    # prompt prefix (bounded), filenames are marked on the stored message.
    attachments_prefix = ""
    attached_names: list[str] = []
    file_service = _file_service_of(runtime)
    if request.file_ids and file_service is not None:
        try:
            infos = await file_service.get_extracted(request.file_ids[:10])
            sections = []
            for fid in request.file_ids[:10]:
                info = infos.get(fid)
                if info is None:
                    continue
                attached_names.append(info["filename"])
                text = info.get("extracted_text")
                if text:
                    sections.append(f"=== File: {info['filename']} ===\n{text}")
                else:
                    sections.append(
                        f"=== File: {info['filename']} ===\n"
                        f"(extraction: {info.get('extraction_status', 'pending')} — "
                        "utilisez read_file pour le contenu)")
            if sections:
                attachments_prefix = "\n\n".join(sections)
        except Exception:
            logger.warning("file attachment resolution failed", exc_info=True)

    stored_content = request.message
    if attached_names:
        stored_content += "\n[Pièces jointes : " + ", ".join(attached_names) + "]"
    await store.append(meta.id, role="user", content=stored_content)

    history_prefix = "\n\n".join(
        p for p in (window.summary, attachments_prefix) if p
    ) or None

    # Facturation à l'itération : chaque appel LLM de la boucle agent est
    # prépayé via credit_gate ; l'agent s'arrête proprement si le solde
    # devient insuffisant en cours de traitement.
    iteration_billing = bool(owner_id) and settings.CREDITS_PER_ITERATION > 0
    iterations_billed = 0
    credit_gate = None
    if iteration_billing:
        async def credit_gate() -> str | None:
            nonlocal iterations_billed
            try:
                await billing_service.debit(
                    owner_id, settings.CREDITS_PER_ITERATION,
                    reason="usage", ref_id=meta.id,
                )
            except InsufficientCredits as exc:
                return (
                    "Crédits épuisés : il reste "
                    f"{exc.balance} crédit(s) et cette étape en coûte "
                    f"{exc.required}. Rechargez vos crédits pour poursuivre."
                )
            iterations_billed += 1
            return None

    run_result = await agent_runtime.process_intent_with_context(
        user_message=request.message,
        history=window.messages,
        history_prefix=history_prefix,
        progress_callback=progress_callback,
        context_entity=meta.context_entity,
        known_entities=list(meta.known_entities),
        credit_gate=credit_gate,
    )

    view = _extract_view(run_result.context, view_registry)
    view_type, view_data = _compact_view_for_storage(view)
    await store.append(
        meta.id, role="assistant", content=run_result.response,
        view_type=view_type, view_data=view_data,
    )

    focus = extract_focus_entity(run_result.context)
    known = extract_known_entities(run_result.context)
    merged_known = list(dict.fromkeys([*meta.known_entities, *known]))[:30]
    await store.update_state(
        meta.id,
        context_entity=focus or meta.context_entity,
        known_entities=merged_known,
    )

    schedule_compaction(store, meta.id, agent_runtime.llm_adapter)

    if owner_id:
        try:
            if not iteration_billing:
                await billing_service.debit(owner_id, settings.CREDITS_PER_MESSAGE, reason="usage", ref_id=meta.id)
        except InsufficientCredits:
            pass  # solde contrôlé en amont ; on trace quand même l'usage
        try:
            await billing_service.record_usage(
                account_id=owner_id,
                conversation_id=meta.id,
                model=getattr(agent_runtime.llm_adapter, "model_name", None),
                iterations=iterations_billed if iteration_billing else None,
                credits_charged=(
                    iterations_billed * settings.CREDITS_PER_ITERATION
                    if iteration_billing else settings.CREDITS_PER_MESSAGE
                ),
            )
        except Exception:
            logger.warning("billing: record_usage failed", exc_info=True)

    return ChatResponse(
        conversation_id=meta.id,
        response=run_result.response,
        view=view,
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
        runtime, owner_id = await _resolve_runtime(http_request, project_id=request.project_id)
        if owner_id:
            required = settings.CREDITS_PER_ITERATION or settings.CREDITS_PER_MESSAGE
            balance = await billing_service.balance(owner_id)
            if balance < required:
                raise HTTPException(
                    status_code=402,
                    detail={
                        "code": "INSUFFICIENT_CREDITS",
                        "balance": balance,
                        "required": required,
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
    runtime, owner_id = await _resolve_runtime(http_request, project_id=request.project_id)
    if owner_id:
        required = settings.CREDITS_PER_ITERATION or settings.CREDITS_PER_MESSAGE
        balance = await billing_service.balance(owner_id)
        if balance < required:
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
    seq: int
    role: str
    content: str
    timestamp: str
    view_type: str | None = None
    view_data: dict[str, Any] | None = None


class ConversationListItem(BaseModel):
    id: str
    title: str | None
    message_count: int
    created_at: str
    updated_at: str


class ConversationListResponse(BaseModel):
    items: list[ConversationListItem]
    next_cursor: str | None = None


class SessionSchema(BaseModel):
    id: str
    title: str | None = None
    messages: list[MessageSchema]
    created_at: str
    updated_at: str
    next_cursor: str | None = None


class RenameRequest(BaseModel):
    title: str = Field(..., min_length=1, max_length=160)


@router.get("/conversations", response_model=ConversationListResponse)
async def list_conversations(http_request: Request, project_id: str | None = None, cursor: str | None = None, limit: int = 50) -> ConversationListResponse:
    """Lists the caller's conversations in a project, most recent first."""
    runtime, _ = await _resolve_runtime(http_request, project_id=project_id)
    items, next_cursor = await _store_of(runtime).list_conversations(cursor=cursor, limit=limit)
    return ConversationListResponse(
        items=[ConversationListItem(**vars(m) if not isinstance(m, dict) else m) for m in items],
        next_cursor=next_cursor,
    )


@router.post("/conversations", response_model=ConversationListItem, status_code=status.HTTP_201_CREATED)
async def create_conversation(http_request: Request, project_id: str | None = None) -> ConversationListItem:
    """Creates an empty conversation (optional — chat creates one lazily)."""
    runtime, _ = await _resolve_runtime(http_request, project_id=project_id)
    meta = await _store_of(runtime).get_or_create(None)
    return ConversationListItem(
        id=meta.id, title=meta.title, message_count=meta.message_count,
        created_at=meta.created_at, updated_at=meta.updated_at,
    )


@router.get("/conversations/{conversation_id}", response_model=SessionSchema)
async def get_conversation_session(
    conversation_id: str,
    http_request: Request,
    project_id: str | None = None,
    cursor: str | None = None,
    limit: int = 200,
) -> SessionSchema:
    """Retrieves conversation message history (scoped to the project store)."""
    runtime, _ = await _resolve_runtime(http_request, project_id=project_id)
    store = _store_of(runtime)
    meta = await store.get_conversation(conversation_id)
    if meta is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Conversation introuvable.")
    messages, next_cursor = await store.list_messages(conversation_id, cursor=cursor, limit=limit)
    return SessionSchema(
        id=meta.id,
        title=meta.title,
        messages=[
            MessageSchema(
                id=m.id, seq=m.seq, role=m.role, content=m.content,
                timestamp=m.created_at, view_type=m.view_type, view_data=m.view_data,
            )
            for m in messages
        ],
        created_at=meta.created_at,
        updated_at=meta.updated_at,
        next_cursor=next_cursor,
    )


@router.patch("/conversations/{conversation_id}", response_model=ConversationListItem)
async def rename_conversation(
    conversation_id: str, payload: RenameRequest, http_request: Request,
    project_id: str | None = None,
) -> ConversationListItem:
    runtime, _ = await _resolve_runtime(http_request, project_id=project_id)
    store = _store_of(runtime)
    meta = await store.get_conversation(conversation_id)
    if meta is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Conversation introuvable.")
    await store.rename(conversation_id, payload.title)
    meta = await store.get_conversation(conversation_id)
    return ConversationListItem(
        id=meta.id, title=meta.title, message_count=meta.message_count,
        created_at=meta.created_at, updated_at=meta.updated_at,
    )


@router.delete("/conversations/{conversation_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_conversation(conversation_id: str, http_request: Request, project_id: str | None = None) -> None:
    runtime, _ = await _resolve_runtime(http_request, project_id=project_id)
    store = _store_of(runtime)
    meta = await store.get_conversation(conversation_id)
    if meta is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Conversation introuvable.")
    await store.delete(conversation_id)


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


# ---------------------------------------------------------------------------
# AX-14 — Organization & projects
# ---------------------------------------------------------------------------


class ProjectCreateRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=160)


@router.get("/org/overview")
async def org_overview(http_request: Request):
    """Caller org identity, role and visible projects (ensures personal org)."""
    account = await current_account(http_request)
    await org_service.ensure_personal_org(account)
    return await org_service.org_overview(account.id)


@router.get("/org/projects")
async def org_projects(http_request: Request):
    account = await current_account(http_request)
    await org_service.ensure_personal_org(account)
    return {"projects": await org_service.list_projects(account.id)}


@router.post("/org/projects", status_code=status.HTTP_201_CREATED)
async def org_create_project(payload: ProjectCreateRequest, http_request: Request):
    """Create a workspace (owner/admin). Provisions dir + manifest + DB lazily."""
    account = await current_account(http_request)
    await org_service.ensure_personal_org(account)
    try:
        project = await org_service.create_project(account.id, payload.name)
    except ProjectAccessDenied as e:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e))
    except OrgError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    return {
        "id": project.id, "name": project.name, "slug": project.slug,
        "status": project.status,
    }


class MemberAddRequest(BaseModel):
    email: str = Field(..., min_length=3, max_length=255)
    project_id: str | None = None
    role: str = Field(default="editor")


class MemberRoleRequest(BaseModel):
    role: str = Field(..., min_length=1, max_length=16)


@router.get("/org/members")
async def org_members(http_request: Request):
    account = await current_account(http_request)
    return await org_service.list_members(account.id)


@router.post("/org/members", status_code=status.HTTP_201_CREATED)
async def org_add_member(payload: MemberAddRequest, http_request: Request):
    """Add an existing account to the org, optionally scoped to a project."""
    account = await current_account(http_request)
    try:
        return await org_service.add_member(
            account.id, payload.email,
            project_id=payload.project_id, project_role=payload.role,
        )
    except ProjectAccessDenied as e:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e))
    except OrgError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))


@router.put("/org/projects/{project_id}/members/{member_id}")
async def org_set_member_role(
    project_id: str, member_id: str,
    payload: MemberRoleRequest, http_request: Request,
):
    account = await current_account(http_request)
    try:
        return await org_service.set_project_role(
            account.id, project_id, member_id, payload.role,
        )
    except ProjectAccessDenied as e:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e))
    except OrgError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))


@router.delete("/org/members/{member_id}")
async def org_remove_member(
    member_id: str,
    http_request: Request,
    project_id: str | None = None,
):
    """Remove a project assignment (?project_id=) or org membership entirely."""
    account = await current_account(http_request)
    try:
        return await org_service.remove_member(
            account.id, member_id, project_id=project_id,
        )
    except ProjectAccessDenied as e:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e))
    except OrgError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))


# ---------------------------------------------------------------------------
# AX-15 — Pièces jointes (upload/list/download/delete) — SaaS per-project
# ---------------------------------------------------------------------------


def _require_file_service(runtime: Any) -> Any:
    svc = _file_service_of(runtime)
    if svc is None:
        raise HTTPException(status_code=404, detail="Les pièces jointes ne sont pas disponibles dans ce mode.")
    return svc


async def _caller_plan(account_id: str | None) -> str | None:
    if not account_id:
        return None
    try:
        sub = await billing_service.subscription(account_id)
        return (sub or {}).get("plan")
    except Exception:
        return None


@router.post("/files", status_code=status.HTTP_201_CREATED)
async def upload_file(
    http_request: Request,
    file: UploadFile = File(...),
    project_id: str | None = None,
    conversation_id: str | None = None,
    entity: str | None = None,
    record_id: str | None = None,
):
    """Upload an attachment into the resolved workspace (max size/plan quota)."""
    runtime, owner_id = await _resolve_runtime(http_request, project_id=project_id)
    _write_guard(runtime)
    svc = _require_file_service(runtime)
    data = await file.read()
    try:
        meta = await svc.upload(
            filename=file.filename or "fichier",
            mime=file.content_type,
            data=data,
            uploaded_by=owner_id,
            plan=await _caller_plan(owner_id),
            conversation_id=conversation_id,
            entity=entity,
            record_id=record_id,
        )
    except FileTooLarge as e:
        raise HTTPException(status_code=413, detail=str(e))
    except FileQuotaExceeded as e:
        raise HTTPException(status_code=429, detail=str(e))
    except FileError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return meta


@router.get("/files")
async def list_files(http_request: Request, project_id: str | None = None,
                     entity: str | None = None, record_id: str | None = None):
    runtime, _ = await _resolve_runtime(http_request, project_id=project_id)
    svc = _require_file_service(runtime)
    files = await svc.list(entity=entity, record_id=record_id)
    return {"files": files, "storage_used_bytes": await svc.storage_used()}


class FileLinkRequest(BaseModel):
    entity: str | None = None
    record_id: str | None = None


@router.post("/files/{file_id}/link")
async def link_file(file_id: str, payload: FileLinkRequest,
                    http_request: Request, project_id: str | None = None):
    """AX-16 V3 : attache/détache un fichier à un enregistrement (null = détacher)."""
    runtime, _ = await _resolve_runtime(http_request, project_id=project_id)
    _write_guard(runtime)
    svc = _require_file_service(runtime)
    try:
        return await svc.set_link(file_id, payload.entity, payload.record_id)
    except FileNotFound as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.get("/files/{file_id}/download")
async def download_file(file_id: str, http_request: Request, project_id: str | None = None,
                        inline: bool = False):
    runtime, _ = await _resolve_runtime(http_request, project_id=project_id)
    svc = _require_file_service(runtime)
    try:
        found = await svc.get_bytes(file_id)
    except FileNotFound as e:
        raise HTTPException(status_code=404, detail=str(e))
    if found is None:
        raise HTTPException(status_code=404, detail="Fichier introuvable.")
    meta, data = found
    # inline=1 → affichage navigateur (vignettes photo) au lieu du téléchargement
    disposition = "inline" if inline else "attachment"
    return Response(
        content=data,
        media_type=meta["mime"],
        headers={"Content-Disposition": f'{disposition}; filename="{meta["filename"]}"'},
    )


@router.get("/files/{file_id}/content")
async def file_content(file_id: str, http_request: Request, project_id: str | None = None):
    """Extracted text preview (bounded) for the UI."""
    runtime, _ = await _resolve_runtime(http_request, project_id=project_id)
    svc = _require_file_service(runtime)
    infos = await svc.get_extracted([file_id])
    info = infos.get(file_id)
    if info is None:
        raise HTTPException(status_code=404, detail="Fichier introuvable.")
    return {
        "file_id": file_id,
        "extraction_status": info["extraction_status"],
        "content": (info.get("extracted_text") or "")[:20000],
    }


@router.delete("/files/{file_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_file(file_id: str, http_request: Request, project_id: str | None = None):
    runtime, _ = await _resolve_runtime(http_request, project_id=project_id)
    _write_guard(runtime)
    svc = _require_file_service(runtime)
    try:
        await svc.delete(file_id)
    except FileNotFound as e:
        raise HTTPException(status_code=404, detail=str(e))
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ---------------------------------------------------------------------------
# AX-16 — Vues interactives : CRUD direct sur les enregistrements
# ---------------------------------------------------------------------------


def _semantic_of(runtime: Any) -> Any:
    return runtime.semantic_service if isinstance(runtime, TenantRuntime) else runtime["semantic_service"]


def _session_factory_of(runtime: Any) -> Any:
    return runtime.session_factory if isinstance(runtime, TenantRuntime) else runtime.get("session_factory")


def _schema_of(runtime: Any) -> Any:
    return getattr(runtime, "schema", None) if isinstance(runtime, TenantRuntime) else runtime.get("schema")


def _can_write(runtime: Any) -> bool:
    """Viewer projects are structurally read-only (AX-14)."""
    if isinstance(runtime, TenantRuntime):
        return runtime.project_role != "viewer"
    return True  # legacy mono-tenant : pas de rôles


def _entity_or_404(runtime: Any, entity: str) -> Any:
    entity_def = _semantic_of(runtime).get_entity_details(entity)
    if entity_def is None:
        raise HTTPException(status_code=404, detail=f"Entité « {entity} » inconnue.")
    return entity_def


def _mutation_engine(runtime: Any) -> Any:
    from axora.data.mutation_engine import MutationEngine
    return MutationEngine(_semantic_of(runtime), _schema_of(runtime))


@router.get("/records/schema")
async def record_schema(http_request: Request, entity: str, project_id: str | None = None):
    """Attribute metadata for dynamic edit forms."""
    runtime, _ = await _resolve_runtime(http_request, project_id=project_id)
    entity_def = _entity_or_404(runtime, entity)
    return {
        "entity": entity,
        "label": entity_def.label,
        "id_column": entity_def.storage.id,
        "can_write": _can_write(runtime),
        "attributes": {
            name: {
                "column": attr.column,
                "type": attr.type,
                "label": attr.label or name,
                "required": name in getattr(entity_def, "required", []) or False,
                "allowed_values": attr.allowed_values,
                "hidden": bool(getattr(attr, "hidden", False)),
            }
            for name, attr in entity_def.attributes.items()
        },
        "relationships": {
            name: {
                "target": rel.target,
                "cardinality": rel.cardinality,
                "column": rel.column,
                "label": name,
            }
            for name, rel in entity_def.relationships.items()
        },
    }


@router.get("/records/{entity}/{record_id}")
async def get_record(entity: str, record_id: str, http_request: Request, project_id: str | None = None):
    runtime, _ = await _resolve_runtime(http_request, project_id=project_id)
    entity_def = _entity_or_404(runtime, entity)
    sf = _session_factory_of(runtime)
    if sf is None:
        raise HTTPException(status_code=404, detail="Lecture directe indisponible dans ce mode.")
    from axora.data.dynamic_models import get_dynamic_table
    from sqlalchemy import select
    table_obj = get_dynamic_table(entity_def.storage.table, _semantic_of(runtime), _schema_of(runtime))
    pk_col = entity_def.storage.id
    async with sf() as session:
        row = (await session.execute(
            select(table_obj).where(table_obj.c[pk_col] == record_id)
        )).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Enregistrement introuvable.")
    return dict(row._mapping)


class RecordWriteRequest(BaseModel):
    entity: str
    data: dict[str, Any] = Field(default_factory=dict)


def _write_guard(runtime: Any) -> None:
    if not _can_write(runtime):
        raise HTTPException(status_code=403, detail="Accès lecture seule sur cet espace.")


@router.post("/records", status_code=status.HTTP_201_CREATED)
async def create_record(payload: RecordWriteRequest, http_request: Request, project_id: str | None = None):
    runtime, _ = await _resolve_runtime(http_request, project_id=project_id)
    _write_guard(runtime)
    _entity_or_404(runtime, payload.entity)
    sf = _session_factory_of(runtime)
    if sf is None:
        raise HTTPException(status_code=404, detail="Écriture indisponible dans ce mode.")
    engine = _mutation_engine(runtime)
    try:
        async with sf() as session:
            async with session.begin():
                record = await engine.create_record(session, payload.entity, payload.data)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return record


@router.patch("/records/{entity}/{record_id}")
async def update_record(entity: str, record_id: str, payload: RecordWriteRequest,
                        http_request: Request, project_id: str | None = None):
    runtime, _ = await _resolve_runtime(http_request, project_id=project_id)
    _write_guard(runtime)
    _entity_or_404(runtime, entity)
    sf = _session_factory_of(runtime)
    if sf is None:
        raise HTTPException(status_code=404, detail="Écriture indisponible dans ce mode.")
    engine = _mutation_engine(runtime)
    try:
        async with sf() as session:
            async with session.begin():
                record = await engine.update_record(session, entity, record_id, payload.data)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return record


@router.delete("/records/{entity}/{record_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_record(entity: str, record_id: str, http_request: Request, project_id: str | None = None):
    runtime, _ = await _resolve_runtime(http_request, project_id=project_id)
    _write_guard(runtime)
    _entity_or_404(runtime, entity)
    sf = _session_factory_of(runtime)
    if sf is None:
        raise HTTPException(status_code=404, detail="Suppression indisponible dans ce mode.")
    engine = _mutation_engine(runtime)
    try:
        async with sf() as session:
            async with session.begin():
                await engine.delete_record(session, entity, record_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ---------------------------------------------------------------------------
# AX-16 — Pagination serveur + export CSV/XLSX (mêmes filtres que la vue)
# ---------------------------------------------------------------------------

EXPORT_MAX_ROWS = 5000


class RecordsQueryRequest(BaseModel):
    entity: str
    select: list[str] | None = None
    filters: list[dict[str, Any]] | None = None
    sort: dict[str, Any] | None = None
    limit: int = Field(default=50, ge=1, le=200)
    offset: int = Field(default=0, ge=0)
    enrich: bool = True


class RecordsExportRequest(RecordsQueryRequest):
    format: Literal["csv", "xlsx"] = "csv"
    limit: int = Field(default=EXPORT_MAX_ROWS, ge=1, le=EXPORT_MAX_ROWS)


def _query_engine_of(runtime: Any) -> Any:
    from axora.data.query_engine import QueryEngine
    return QueryEngine(_semantic_of(runtime), _schema_of(runtime))


@router.post("/records/query")
async def query_records_page(payload: RecordsQueryRequest, http_request: Request,
                             project_id: str | None = None):
    """Paginated read — same semantic filters as the originating view."""
    runtime, _ = await _resolve_runtime(http_request, project_id=project_id)
    entity_def = _entity_or_404(runtime, payload.entity)
    sf = _session_factory_of(runtime)
    if sf is None:
        raise HTTPException(status_code=404, detail="Lecture directe indisponible dans ce mode.")
    engine = _query_engine_of(runtime)
    try:
        async with sf() as session:
            page = await engine.query_page(
                session, payload.entity,
                select_fields=payload.select, filters=payload.filters,
                sort=payload.sort, limit=payload.limit, offset=payload.offset,
                enrich=payload.enrich,
            )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {
        "entity": payload.entity,
        "id_column": entity_def.storage.id,
        "can_write": _can_write(runtime),
        "total": page["total"],
        "rows": page["rows"],
    }


def _export_cell(value: Any) -> Any:
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        return ", ".join(str(v) for v in value)
    if isinstance(value, dict):
        return json.dumps(value, ensure_ascii=False, default=str)
    return value


def _export_columns(entity_def: Any, rows: list[dict[str, Any]]) -> list[tuple[str, str]]:
    """(header, key) — attributs du manifeste d'abord (label lisible), extras ensuite."""
    cols: list[tuple[str, str]] = []
    seen: set[str] = set()
    if entity_def is not None:
        for name, attr in entity_def.attributes.items():
            cols.append((attr.label or name, name))
            seen.add(name)
    pk = entity_def.storage.id if entity_def is not None else "id"
    for row in rows:
        for key in row.keys():
            if key not in seen and key != pk:
                cols.append((key, key))
                seen.add(key)
        if len(cols) > 200:  # garde-fou
            break
    return cols


@router.post("/records/export")
async def export_records(payload: RecordsExportRequest, http_request: Request,
                         project_id: str | None = None):
    """Export CSV/XLSX of the query — respects the view's filters."""
    runtime, _ = await _resolve_runtime(http_request, project_id=project_id)
    entity_def = _entity_or_404(runtime, payload.entity)
    sf = _session_factory_of(runtime)
    if sf is None:
        raise HTTPException(status_code=404, detail="Export indisponible dans ce mode.")
    engine = _query_engine_of(runtime)
    try:
        async with sf() as session:
            page = await engine.query_page(
                session, payload.entity,
                select_fields=payload.select, filters=payload.filters,
                sort=payload.sort, limit=payload.limit, offset=0,
                enrich=payload.enrich,
            )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    rows = page["rows"]
    cols = _export_columns(entity_def, rows)
    truncated = page["total"] > len(rows)
    slug = "".join(c if c.isalnum() else "_" for c in (entity_def.label or payload.entity)).strip("_") or "export"
    date_tag = datetime.datetime.now().strftime("%Y%m%d")

    if payload.format == "csv":
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow([h for h, _ in cols])
        for row in rows:
            writer.writerow([_export_cell(row.get(k)) for _, k in cols])
        content = buf.getvalue().encode("utf-8-sig")  # BOM → Excel lit l'UTF-8
        media = "text/csv; charset=utf-8"
        ext = "csv"
    else:
        from openpyxl import Workbook
        wb = Workbook()
        ws = wb.active
        ws.title = (entity_def.label or payload.entity)[:31]
        ws.append([h for h, _ in cols])
        for row in rows:
            ws.append([_export_cell(row.get(k)) for _, k in cols])
        buf = io.BytesIO()
        wb.save(buf)
        content = buf.getvalue()
        media = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        ext = "xlsx"

    filename = f"{slug}_{date_tag}.{ext}"
    return Response(
        content=content, media_type=media,
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-Export-Rows": str(len(rows)),
            "X-Export-Total": str(page["total"]),
            **({"X-Export-Truncated": "true"} if truncated else {}),
        },
    )


@router.get("/views/types")
async def list_view_types(http_request: Request):
    """Lists registered extensible view types."""
    runtime, _ = await _resolve_runtime(http_request)
    view_registry = runtime.view_registry if isinstance(runtime, TenantRuntime) else runtime["view_registry"]
    return {
        "view_types": view_registry.list_types()
    }

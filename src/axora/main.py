from pathlib import Path
import logging

logging.basicConfig(level=logging.INFO)

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from axora.api.routes import router as api_router
from axora.auth.routes import router as auth_router
from axora.billing.routes import router as billing_router
from axora.payments.routes import router as payments_router

logger = logging.getLogger("axora.health")

app = FastAPI(
    title="Axora API & Dashboard",
    description="From intent to action. Conversational Agent API & Web UI Dashboard",
    version="0.5.0",
)

# Enable CORS for Next.js web application and cross-origin requests
app.add_middleware(
    CORSMiddleware,
    allow_origins=["localhost:3000", "http://localhost:3000", "http://127.0.0.1:3000"],
    allow_credentials=True,
    allow_methods=["POST", "GET", "PUT", "DELETE", "OPTIONS"],
    allow_headers=["*"],
)

app.include_router(api_router)
app.include_router(auth_router)
app.include_router(billing_router)
app.include_router(payments_router)

# Static assets (vendored JS libs: echarts, mermaid) — offline-first
WEB_DIR = Path("src/axora/web")
if WEB_DIR.is_dir():
    app.mount("/static", StaticFiles(directory=WEB_DIR), name="static")

HTML_PATH = Path("src/axora/web/index.html")


@app.on_event("startup")
async def _init_control_plane() -> None:
    """Create/migrate control-plane tables (accounts, billing) at boot.

    Alembic est la source de vérité du schéma ; ensure_*_schema reste le
    fallback si Alembic est indisponible ou échoue.
    """
    try:
        import asyncio

        from axora.platform.migrations import run_control_migrations

        await asyncio.to_thread(run_control_migrations)
        logger.info("Control plane ready (alembic).")
        return
    except Exception:
        logger.exception("Alembic migrations failed — fallback ensure_*_schema.")
    try:
        from axora.auth.deps import auth_service
        from axora.billing.models import ensure_billing_schema
        from axora.orgs.models import ensure_org_schema
        from axora.llm.credentials import ensure_llm_credentials_schema
        from axora.payments.models import ensure_payments_schema
        from axora.platform.control_db import engine as control_engine

        await auth_service.ensure_schema()
        await ensure_billing_schema(control_engine)
        await ensure_org_schema(control_engine)
        await ensure_payments_schema(control_engine)
        await ensure_llm_credentials_schema(control_engine)
        logger.info("Control plane ready.")
    except Exception:
        logger.exception("Control plane init failed.")


@app.get("/health", tags=["Health"])
async def health_check() -> dict[str, object]:
    """Report whether the API process is responding."""
    from axora.config import settings

    return {
        "status": "ok",
        "service": "axora",
        "auth_required": settings.AUTH_REQUIRED,
    }


async def _database_is_ready() -> bool:
    from axora.data.database import engine

    try:
        async with engine.connect() as connection:
            await connection.execute(text("SELECT 1"))
        return True
    except SQLAlchemyError:
        logger.exception("Database readiness check failed.")
        return False


@app.get("/health/ready", tags=["Health"])
async def readiness_check() -> dict[str, str]:
    """Report readiness only when the API can reach its configured database."""
    if not await _database_is_ready():
        raise HTTPException(
            status_code=503,
            detail={"status": "not_ready", "database": "unavailable"},
        )
    return {"status": "ready", "service": "axora", "database": "ready"}


async def _schema_status() -> dict[str, object]:
    """Compare the semantic manifest expectations with the live database schema."""
    from pathlib import Path

    from axora.config import settings

    manifest = Path(settings.SEMANTIC_MODEL_PATH)
    if not manifest.is_file():
        return {"status": "unavailable", "detail": "manifeste introuvable"}

    try:
        from sqlalchemy import inspect

        from axora.data.database import engine
        from axora.data.dynamic_models import build_dynamic_tables
        from axora.semantic.service import SemanticModelService

        semantic_service = SemanticModelService.from_yaml(manifest)
        expected = set(build_dynamic_tables(semantic_service).keys())
        async with engine.connect() as connection:
            existing = set(
                await connection.run_sync(
                    lambda conn: inspect(conn).get_table_names()
                )
            )
        missing = sorted(expected - existing)
        return {
            "status": "ready" if not missing else "degraded",
            "manifest": manifest.name,
            "expected_tables": len(expected),
            "missing_tables": missing,
        }
    except Exception as exc:  # noqa: BLE001 - health endpoint must not crash
        logger.warning("Schema readiness check failed: %s", exc)
        return {"status": "unavailable", "detail": "inspection impossible"}


def _llm_status() -> dict[str, object]:
    """Report the configured LLM provider without exposing any credential."""
    from axora.config import settings
    from axora.llm.provider import get_llm_adapter
    from axora.setup.llm_setup import PROVIDER_SPECS

    adapter = get_llm_adapter()
    provider = adapter.provider_name
    spec = PROVIDER_SPECS.get(provider)
    key_configured = False
    if spec is not None and spec.env_key:
        key_configured = bool(getattr(settings, spec.env_key, ""))
    elif provider != "mock":
        key_configured = bool(settings.LLM_API_KEY)
    return {
        "status": "ready" if provider == "mock" or key_configured or (spec and spec.local) else "degraded",
        "provider": provider,
        "model": adapter.model_name,
        "mode": "demo" if provider == "mock" else "remote",
        "key_configured": key_configured,
    }


@app.get("/health/components", tags=["Health"])
async def components_check() -> dict[str, object]:
    """Detailed readiness: API, database, schema and LLM, without secrets."""
    db_ready = await _database_is_ready()
    schema = await _schema_status() if db_ready else {"status": "unavailable", "detail": "base indisponible"}
    llm = _llm_status()

    degraded = (
        not db_ready
        or schema.get("status") != "ready"
        or llm.get("status") == "degraded"
    )
    return {
        "status": "degraded" if degraded else "ready",
        "service": "axora",
        "components": {
            "api": {"status": "ready"},
            "database": {"status": "ready" if db_ready else "unavailable"},
            "schema": schema,
            "llm": llm,
        },
    }


LANDING_PATH = Path("src/axora/web/landing.html")
ACCOUNT_PATH = Path("src/axora/web/account.html")
BACKOFFICE_PATH = Path("src/axora/web/backoffice.html")


@app.get("/", tags=["Root"])
async def root():
    """Product landing page."""
    if LANDING_PATH.is_file():
        return FileResponse(LANDING_PATH)
    return {
        "name": "Axora",
        "message": "From intent to action.",
        "status": "running",
    }


@app.get("/account", tags=["UI Dashboard"])
async def serve_account():
    """Serves the account/billing page."""
    if ACCOUNT_PATH.is_file():
        return FileResponse(ACCOUNT_PATH)
    raise HTTPException(status_code=404, detail="account page unavailable")


@app.get("/backoffice", tags=["UI Dashboard"])
async def serve_backoffice():
    """Serves the platform admin backoffice (role=admin requis côté API)."""
    if BACKOFFICE_PATH.is_file():
        return FileResponse(BACKOFFICE_PATH)
    raise HTTPException(status_code=404, detail="backoffice page unavailable")


@app.get("/ui", tags=["UI Dashboard"])
@app.get("/dashboard", tags=["UI Dashboard"])
async def serve_ui():
    """Serves the Axora Web UI Dashboard."""
    if HTML_PATH.is_file():
        return FileResponse(HTML_PATH)
    return {"status": "running", "name": "Axora", "message": "From intent to action."}

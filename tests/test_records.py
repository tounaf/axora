"""AX-16 — Vues interactives : delete_record, __rid dans les builders, _can_write."""

import uuid

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from axora.api.routes import _can_write
from axora.data.dynamic_models import build_dynamic_tables, get_dynamic_table, metadata
from axora.data.mutation_engine import MutationEngine
from axora.semantic.service import SemanticModelService
from axora.tenants.manager import TenantRuntime
from axora.views.builders import DynamicGridViewBuilder, DynamicTableViewBuilder

YAML_PATH = "src/axora/semantic/definitions/gestion_paroissiale.yaml"


@pytest_asyncio.fixture
async def in_memory_db():
    semantic_service = SemanticModelService.from_yaml(YAML_PATH)
    build_dynamic_tables(semantic_service)
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(metadata.create_all)
    session_factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    engine_mut = MutationEngine(semantic_service)
    async with session_factory() as session:
        async with session.begin():
            p = await engine_mut.create_record(session, "Paroisse", {"nom": "Andranovelona"})
    yield session_factory, semantic_service, p["id"]
    await engine.dispose()


@pytest.mark.asyncio
async def test_delete_record_removes_row(in_memory_db):
    session_factory, semantic_service, paroisse_id = in_memory_db
    engine = MutationEngine(semantic_service)
    async with session_factory() as session:
        async with session.begin():
            await engine.delete_record(session, "Paroisse", paroisse_id)
    async with session_factory() as session:
        table = get_dynamic_table("paroisse", semantic_service)
        rows = (await session.execute(select(table))).fetchall()
        assert rows == []


@pytest.mark.asyncio
async def test_delete_record_unknown_raises(in_memory_db):
    session_factory, semantic_service, _ = in_memory_db
    engine = MutationEngine(semantic_service)
    async with session_factory() as session:
        async with session.begin():
            with pytest.raises(ValueError):
                await engine.delete_record(session, "Paroisse", str(uuid.uuid4()))


def test_can_write_roles():
    base = dict(
        account_id="a", project_id="p", manifest_path=None, engine=None,
        session_factory=None, semantic_service=None, schema=None,
        observation_store=None, conversation_store=None, file_service=None,
        tool_registry=None, view_registry=None, agent_runtime=None,
    )
    assert _can_write(TenantRuntime(project_role="viewer", **base)) is False
    assert _can_write(TenantRuntime(project_role="editor", **base)) is True
    assert _can_write(TenantRuntime(project_role="admin", **base)) is True
    assert _can_write({"semantic_service": None}) is True  # legacy dict runtime


def test_table_builder_exposes_rid():
    semantic = SemanticModelService.from_yaml(YAML_PATH)
    builder = DynamicTableViewBuilder(semantic)
    entity_def = semantic.get_entity_details("Paroisse")
    rid_key = entity_def.storage.id
    rec = {"nom": "Test", rid_key: str(uuid.uuid4()), "id": str(uuid.uuid4())}
    payload = builder.build([rec], entity_name="Paroisse", title="Test")
    row = payload.data["rows"][0]
    assert row["__rid"] == rec[rid_key]
    assert payload.data["entity"] == "Paroisse"
    # L'observation source n'est pas mutée
    assert "__rid" not in rec


def test_grid_builder_exposes_record_id_and_raw_data():
    semantic = SemanticModelService.from_yaml(YAML_PATH)
    builder = DynamicGridViewBuilder(semantic)
    entity_def = semantic.get_entity_details("Paroisse")
    rid_key = entity_def.storage.id
    rid = str(uuid.uuid4())
    rec = {"nom": "Paroisse Test", rid_key: rid}
    payload = builder.build([rec], entity_name="Paroisse", title="Grille")
    d = payload.data
    assert d["entity"] == "Paroisse"
    assert d["id_column"] == rid_key
    assert d["records"] == [rec]
    assert d["columns"]
    card = next(c for c in d["cards"] if c.get("record_id"))
    assert card["record_id"] == rid
    assert card["record"] == rec

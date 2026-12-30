import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from axora.data.dynamic_models import build_dynamic_tables, metadata
from axora.data.mutation_engine import MutationEngine
from axora.semantic.service import SemanticModelService
from axora.tools.observation_store import ObservationStore
from axora.tools.query_data import QueryDataTool
from axora.tools.render_view import RenderViewTool
from axora.views.builders import DynamicTableViewBuilder
from axora.views.registry import ViewRegistry

YAML_PATH = "src/axora/semantic/definitions/gestion_paroissiale.yaml"


@pytest_asyncio.fixture
async def in_memory_db():
    semantic_service = SemanticModelService.from_yaml(YAML_PATH)
    build_dynamic_tables(semantic_service)

    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(metadata.create_all)

    session_factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    mutation_engine = MutationEngine(semantic_service)

    async with session_factory() as session:
        async with session.begin():
            p1 = await mutation_engine.create_record(session, "Paroisse", {"nom": "Andranovelona"})
            await mutation_engine.create_record(session, "Membre", {
                "paroisse_id": p1["id"],
                "nom": "Rabe",
                "prenom": "Jean",
                "sexe": "HOMME",
                "date_naissance": "1995-05-10",
                "statut_matrimonial": "CELIBATAIRE",
            })
            await mutation_engine.create_record(session, "Membre", {
                "paroisse_id": p1["id"],
                "nom": "Rasoa",
                "prenom": "Marie",
                "sexe": "FEMME",
                "date_naissance": "1998-08-15",
                "statut_matrimonial": "CELIBATAIRE",
            })

    yield session_factory, semantic_service
    await engine.dispose()


@pytest.fixture
def tools(in_memory_db):
    _, semantic_service = in_memory_db
    store = ObservationStore()
    view_registry = ViewRegistry()
    view_registry.register(DynamicTableViewBuilder(semantic_service))
    return store, view_registry, semantic_service


@pytest.mark.asyncio
async def test_render_view_from_observation_id(tools, in_memory_db):
    store, view_registry, semantic_service = tools
    session_factory, _ = in_memory_db

    query_tool = QueryDataTool(semantic_service, session_factory, observation_store=store)
    view_tool = RenderViewTool(view_registry, observation_store=store)

    query_result = await query_tool.execute({"entity": "Membre", "select": ["nom", "prenom"]})
    assert query_result.status == "success"
    observation_id = query_result.data["observation_id"]
    assert observation_id

    view_result = await view_tool.execute({
        "view_type": "table",
        "observation_id": observation_id,
        "title": "Membres",
    })
    assert view_result.status == "success"
    payload = view_result.data
    rows = payload["data"]["rows"]
    assert len(rows) == 2
    noms = {r["nom"] for r in rows}
    assert noms == {"Rabe", "Rasoa"}
    assert payload["data"]["entity"] == "Membre"


@pytest.mark.asyncio
async def test_render_view_unknown_observation_id(tools, in_memory_db):
    _, view_registry, _ = tools
    store = ObservationStore()
    view_tool = RenderViewTool(view_registry, observation_store=store)

    result = await view_tool.execute({"view_type": "table", "observation_id": "obs-inconnu"})
    assert result.status == "error"
    assert result.error_code == "OBSERVATION_NOT_FOUND"


@pytest.mark.asyncio
async def test_render_view_inline_data_still_works(tools):
    _, view_registry, _ = tools
    store = ObservationStore()
    view_tool = RenderViewTool(view_registry, observation_store=store)

    result = await view_tool.execute({
        "view_type": "table",
        "data": [{"nom": "Test"}],
        "entity": "Membre",
    })
    assert result.status == "success"
    assert result.data["data"]["rows"] == [{"nom": "Test"}]


@pytest.mark.asyncio
async def test_query_data_returns_observation_id(tools, in_memory_db):
    store, _, semantic_service = tools
    session_factory, _ = in_memory_db
    query_tool = QueryDataTool(semantic_service, session_factory, observation_store=store)

    result = await query_tool.execute({"entity": "Membre"})
    assert result.status == "success"
    assert result.data["observation_id"] in store._entries
    entry = store.get(result.data["observation_id"])
    assert entry["entity"] == "Membre"
    assert len(entry["records"]) == 2


@pytest.mark.asyncio
async def test_query_data_warns_on_unknown_select_fields(in_memory_db):
    session_factory, semantic_service = in_memory_db
    store = ObservationStore()
    query_tool = QueryDataTool(semantic_service, session_factory, observation_store=store)

    result = await query_tool.execute({
        "entity": "Membre",
        "select": ["nom", "champ_inexistant"],
    })
    assert result.status == "success"
    warnings = result.data.get("warnings") or []
    assert warnings, "expected a warning for the dropped select field"
    assert warnings[0]["code"] == "UNKNOWN_SELECT_FIELDS"
    assert "champ_inexistant" in warnings[0]["fields"]
    assert "nom" in warnings[0]["available_fields"]
    # records still returned, projected on resolved fields only
    assert all("nom" in r for r in result.data["records"])


@pytest.mark.asyncio
async def test_render_view_diagram_gantt_source(tools):
    from axora.views.builders import DiagramViewBuilder

    _, view_registry, _ = tools
    view_registry.register(DiagramViewBuilder())
    store = ObservationStore()
    view_tool = RenderViewTool(view_registry, observation_store=store)

    gantt = "gantt\n    title Planning\n    dateFormat YYYY-MM-DD\n    section Projet\n    Tache A :a1, 2026-12-29, 2027-01-03"
    result = await view_tool.execute({
        "view_type": "diagram",
        "diagram_type": "gantt",
        "source": gantt,
        "title": "Planning",
    })
    assert result.status == "success"
    payload = result.data["data"]
    assert payload["diagram_type"] == "gantt"
    assert payload["source"] == gantt

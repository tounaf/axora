"""AX-16 — query_page : pagination serveur, tri, filtures, spec propagée aux vues."""

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from axora.data.dynamic_models import build_dynamic_tables, metadata
from axora.data.mutation_engine import MutationEngine
from axora.data.query_engine import QueryEngine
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
            p2 = await mutation_engine.create_record(session, "Paroisse", {"nom": "Ambatolampy"})
            for i, nom in enumerate(["Ali", "Boro", "Cira", "Domo", "Elia"]):
                await mutation_engine.create_record(session, "Membre", {
                    "paroisse_id": p1["id"] if i % 2 == 0 else p2["id"],
                    "nom": nom,
                    "prenom": f"Prenom{i}",
                    "sexe": "HOMME",
                    "date_naissance": "1995-05-10",
                    "statut_matrimonial": "CELIBATAIRE",
                })
    yield session_factory, semantic_service
    await engine.dispose()


@pytest.mark.asyncio
async def test_query_page_pagination_and_total(in_memory_db):
    sf, semantic = in_memory_db
    engine = QueryEngine(semantic)
    async with sf() as s:
        p1 = await engine.query_page(s, "Membre", limit=2, offset=0)
        p2 = await engine.query_page(s, "Membre", limit=2, offset=2)
        p3 = await engine.query_page(s, "Membre", limit=2, offset=4)
    assert p1["total"] == 5
    assert len(p1["rows"]) == 2 and len(p2["rows"]) == 2 and len(p3["rows"]) == 1
    # pages disjointes
    ids = {r["id"] for r in p1["rows"] + p2["rows"] + p3["rows"]}
    assert len(ids) == 5


@pytest.mark.asyncio
async def test_query_page_filters_and_sort(in_memory_db):
    sf, semantic = in_memory_db
    engine = QueryEngine(semantic)
    async with sf() as s:
        # Filtre relationnel : membres d'Andranovelona (i pair → 3 membres)
        page = await engine.query_page(
            s, "Membre",
            filters=[{"path": "paroisse.nom", "operator": "equals", "value": "Andranovelona"}],
        )
        assert page["total"] == 3
        # Tri descendant sur nom
        page = await engine.query_page(s, "Membre", sort={"field": "nom", "direction": "desc"}, limit=3)
        noms = [r["nom"] for r in page["rows"]]
        assert noms == sorted(noms, reverse=True)


@pytest.mark.asyncio
async def test_query_page_select_projection_keeps_pk(in_memory_db):
    sf, semantic = in_memory_db
    engine = QueryEngine(semantic)
    async with sf() as s:
        page = await engine.query_page(s, "Membre", select_fields=["nom"], limit=1)
    row = page["rows"][0]
    assert "nom" in row and "id" in row
    assert "prenom" not in row


@pytest.mark.asyncio
async def test_view_payload_carries_query_spec(in_memory_db):
    """query_data → observation → render_view : la spec survit dans view_data."""
    sf, semantic = in_memory_db
    store = ObservationStore()
    registry = ViewRegistry()
    registry.register(DynamicTableViewBuilder(semantic))
    query_tool = QueryDataTool(semantic, sf, observation_store=store)
    view_tool = RenderViewTool(registry, observation_store=store)

    q = await query_tool.execute({
        "entity": "Membre",
        "select": ["nom"],
        "filters": [{"path": "sexe", "operator": "equals", "value": "HOMME"}],
    })
    assert q.status == "success"
    spec = store.get(q.data["observation_id"])["query"]
    assert spec["entity"] == "Membre"
    assert spec["select"] == ["nom"]

    v = await view_tool.execute({
        "view_type": "table", "observation_id": q.data["observation_id"],
    })
    assert v.status == "success"
    assert v.data["data"]["query"]["entity"] == "Membre"
    assert v.data["data"]["query"]["filters"][0]["path"] == "sexe"


@pytest.mark.asyncio
async def test_aggregate_query_has_no_query_spec(in_memory_db):
    """Les agrégats ne produisent pas de spec (pas de pagination ligne à ligne)."""
    sf, semantic = in_memory_db
    store = ObservationStore()
    query_tool = QueryDataTool(semantic, sf, observation_store=store)
    q = await query_tool.execute({
        "entity": "Membre",
        "group_by": ["sexe"],
        "measures": [{"function": "count"}],
    })
    assert q.status == "success"
    assert store.get(q.data["observation_id"])["query"] is None

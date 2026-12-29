import datetime
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from axora.data.dynamic_models import build_dynamic_tables, metadata
from axora.data.mutation_engine import MutationEngine
from axora.data.query_engine import QueryEngine
from axora.semantic.service import SemanticModelService
from axora.tools.query_data import QueryDataTool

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
            z1 = await mutation_engine.create_record(session, "ZoneGeographique", {"paroisse_id": p1["id"], "nom": "Andoharanofotsy"})

            await mutation_engine.create_record(session, "Membre", {
                "paroisse_id": p1["id"],
                "zone_geographique_id": z1["id"],
                "nom": "Rabe",
                "prenom": "Jean",
                "sexe": "HOMME",
                "date_naissance": "1995-05-10",
                "statut_matrimonial": "CELIBATAIRE",
            })
            await mutation_engine.create_record(session, "Membre", {
                "paroisse_id": p1["id"],
                "zone_geographique_id": z1["id"],
                "nom": "Rasoa",
                "prenom": "Marie",
                "sexe": "FEMME",
                "date_naissance": "1998-08-15",
                "statut_matrimonial": "CELIBATAIRE",
            })

    yield session_factory
    await engine.dispose()


@pytest.fixture
def semantic_service():
    return SemanticModelService.from_yaml(YAML_PATH)


@pytest.mark.asyncio
async def test_query_engine_direct_filter(in_memory_db, semantic_service):
    engine = QueryEngine(semantic_service)
    async with in_memory_db() as session:
        results = await engine.execute_query(
            session=session,
            entity_name="Membre",
            select_fields=["nom", "prenom", "statut_matrimonial"],
            filters=[{"path": "nom", "operator": "equals", "value": "Rabe"}],
        )
        assert len(results) == 1
        assert results[0]["nom"] == "Rabe"
        assert results[0]["prenom"] == "Jean"


@pytest.mark.asyncio
async def test_query_engine_relational_filter(in_memory_db, semantic_service):
    engine = QueryEngine(semantic_service)
    async with in_memory_db() as session:
        results = await engine.execute_query(
            session=session,
            entity_name="Membre",
            select_fields=["nom", "prenom"],
            filters=[
                {"path": "paroisse.nom", "operator": "equals", "value": "Andranovelona"},
                {"path": "zone.nom", "operator": "equals", "value": "Andoharanofotsy"},
            ],
        )
        assert len(results) == 2


@pytest.mark.asyncio
async def test_query_data_tool_execution(in_memory_db, semantic_service):
    tool = QueryDataTool(semantic_service, in_memory_db)
    result = await tool.execute(
        {
            "entity": "Membre",
            "select": ["nom", "prenom"],
            "filters": [{"path": "paroisse.nom", "operator": "equals", "value": "Andranovelona"}],
        }
    )
    assert result.status == "success"
    assert result.data["entity"] == "Membre"
    assert result.data["count"] == 2


@pytest.mark.asyncio
async def test_query_engine_group_by_count(in_memory_db, semantic_service):
    engine = QueryEngine(semantic_service)
    async with in_memory_db() as session:
        results = await engine.execute_query(
            session=session,
            entity_name="Membre",
            group_by=["sexe"],
            measures=[{"function": "count"}],
        )
        assert len(results) == 2
        by_sexe = {r["sexe"]: r["count"] for r in results}
        assert by_sexe == {"HOMME": 1, "FEMME": 1}


@pytest.mark.asyncio
async def test_query_engine_bare_count_total(in_memory_db, semantic_service):
    """Regression: count sans field ni group_by perdait le FROM (retournait 1)."""
    engine = QueryEngine(semantic_service)
    async with in_memory_db() as session:
        results = await engine.execute_query(
            session=session,
            entity_name="Membre",
            measures=[{"function": "count"}],
        )
        assert results == [{"count": 2}]


@pytest.mark.asyncio
async def test_query_engine_group_by_relational_path(in_memory_db, semantic_service):
    engine = QueryEngine(semantic_service)
    async with in_memory_db() as session:
        results = await engine.execute_query(
            session=session,
            entity_name="Membre",
            group_by=["paroisse.nom"],
            measures=[{"function": "count"}],
            sort={"field": "count", "direction": "desc"},
        )
        assert len(results) == 1
        assert results[0]["paroisse.nom"] == "Andranovelona"
        assert results[0]["count"] == 2


@pytest.mark.asyncio
async def test_query_engine_aggregate_sort_on_measure(in_memory_db, semantic_service):
    engine = QueryEngine(semantic_service)
    async with in_memory_db() as session:
        results = await engine.execute_query(
            session=session,
            entity_name="Membre",
            group_by=["zone.nom"],
            measures=[{"function": "count"}],
            filters=[{"path": "sexe", "operator": "in", "value": ["HOMME", "FEMME"]}],
            sort={"field": "count", "direction": "asc"},
        )
        assert results[0]["count"] == 2


@pytest.mark.asyncio
async def test_query_engine_group_by_date_grain(in_memory_db, semantic_service):
    """group_by '<date>:<grain>' must bucket rows per period in one query."""
    engine = QueryEngine(semantic_service)
    async with in_memory_db() as session:
        by_year = await engine.execute_query(
            session=session,
            entity_name="Membre",
            group_by=["date_naissance:year"],
            measures=[{"function": "count"}],
        )
        assert {r["date_naissance_year"]: r["count"] for r in by_year} == {"1995": 1, "1998": 1}

        by_month = await engine.execute_query(
            session=session,
            entity_name="Membre",
            group_by=["date_naissance:month"],
            measures=[{"function": "count"}],
            sort={"field": "date_naissance_month", "direction": "asc"},
        )
        assert [r["date_naissance_month"] for r in by_month] == ["1995-05", "1998-08"]


@pytest.mark.asyncio
async def test_query_engine_malformed_filter_is_skipped(in_memory_db, semantic_service):
    engine = QueryEngine(semantic_service)
    async with in_memory_db() as session:
        results = await engine.execute_query(
            session=session,
            entity_name="Membre",
            filters=["nom equals Rabe"],
        )
        assert len(results) == 2


@pytest.mark.asyncio
async def test_query_engine_date_filter_coercion(in_memory_db, semantic_service):
    engine = QueryEngine(semantic_service)
    async with in_memory_db() as session:
        results = await engine.execute_query(
            session=session,
            entity_name="Membre",
            filters=[{"path": "date_naissance", "operator": "greater_than", "value": "1996-01-01"}],
        )
        assert len(results) == 1
        assert results[0]["prenom"] == "Marie"


@pytest.mark.asyncio
async def test_query_engine_during_year_filter(in_memory_db, semantic_service):
    engine = QueryEngine(semantic_service)
    async with in_memory_db() as session:
        results = await engine.execute_query(
            session=session,
            entity_name="Membre",
            filters=[{"path": "date_naissance", "operator": "during", "value": "1998"}],
        )
        assert len(results) == 1
        assert results[0]["prenom"] == "Marie"


@pytest.mark.asyncio
async def test_query_engine_during_month_filter(in_memory_db, semantic_service):
    engine = QueryEngine(semantic_service)
    async with in_memory_db() as session:
        results = await engine.execute_query(
            session=session,
            entity_name="Membre",
            filters=[{"path": "date_naissance", "operator": "during", "value": "1995-05"}],
        )
        assert len(results) == 1
        assert results[0]["prenom"] == "Jean"

        empty = await engine.execute_query(
            session=session,
            entity_name="Membre",
            filters=[{"path": "date_naissance", "operator": "during", "value": "1998-05"}],
        )
        assert empty == []


@pytest.mark.asyncio
async def test_query_engine_during_day_and_invalid(in_memory_db, semantic_service):
    engine = QueryEngine(semantic_service)
    async with in_memory_db() as session:
        results = await engine.execute_query(
            session=session,
            entity_name="Membre",
            filters=[{"path": "date_naissance", "operator": "during", "value": "1998-08-15"}],
        )
        assert len(results) == 1
        assert results[0]["prenom"] == "Marie"

        invalid = await engine.execute_query(
            session=session,
            entity_name="Membre",
            filters=[{"path": "date_naissance", "operator": "during", "value": "pas-une-date"}],
        )
        assert invalid == []


@pytest.mark.asyncio
async def test_query_engine_relational_enrichment(in_memory_db, semantic_service):
    engine = QueryEngine(semantic_service)
    async with in_memory_db() as session:
        results = await engine.execute_query(
            session=session,
            entity_name="Membre",
        )
        assert len(results) == 2
        for rec in results:
            assert "paroisse" in rec
            assert rec["paroisse"] == "Andranovelona"
            assert "zone" in rec
            assert rec["zone"] == "Andoharanofotsy"
            assert "associations" in rec

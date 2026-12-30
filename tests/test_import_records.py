"""AX-16 — import_records : import en masse, dédup, tolérance noms de colonnes."""

import textwrap

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from axora.data.dynamic_models import build_dynamic_tables, get_dynamic_table, metadata
from axora.semantic.service import SemanticModelService
from axora.tools.import_records import ImportRecordsTool

YAML = textwrap.dedent("""
    model:
      name: test_import
      version: "0.1"
      description: Modele de test pour import_records
      entities:
        Employe:
          description: Employe de test
          storage:
            table: employe
            id: id
          attributes:
            id_employe:
              column: employee_id
              type: string
            nom:
              column: nom
              type: string
            date_embauche:
              column: hire_date
              type: date
          relationships:
            manager:
              target: Employe
              cardinality: many-to-one
              column: manager_id
""")


@pytest_asyncio.fixture
async def import_db(tmp_path):
    yaml_path = tmp_path / "model.yaml"
    yaml_path.write_text(YAML)
    semantic = SemanticModelService.from_yaml(str(yaml_path))
    build_dynamic_tables(semantic)
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/t.db", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(metadata.create_all)
    sf = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    yield sf, semantic
    await engine.dispose()


@pytest.mark.asyncio
async def test_import_records_bulk(import_db):
    sf, semantic = import_db
    tool = ImportRecordsTool(semantic, sf)
    result = await tool.execute({
        "entity": "Employe",
        "records": [
            {"id_employe": "E1", "nom": "Alice", "date_embauche": "2020-01-15"},
            {"id_employe": "E2", "nom": "Bob", "date_embauche": "2021-06-30"},
            {"id_employe": "E3", "nom": "Carol"},
        ],
    })
    assert result.status == "success"
    assert result.data["created"] == 3
    assert result.data["error_count"] == 0

    async with sf() as s:
        table = get_dynamic_table("employe", semantic)
        rows = (await s.execute(select(table))).fetchall()
        assert len(rows) == 3
        dates = {r.employee_id: r.hire_date for r in rows}
        assert str(dates["E1"]) == "2020-01-15"


@pytest.mark.asyncio
async def test_import_records_accepts_raw_column_names(import_db):
    """Un payload avec les noms de colonnes bruts (hire_date) est converti."""
    sf, semantic = import_db
    tool = ImportRecordsTool(semantic, sf)
    result = await tool.execute({
        "entity": "Employe",
        "records": [{"employee_id": "E9", "nom": "Zoe", "hire_date": "2019-03-01"}],
    })
    assert result.status == "success"
    assert result.data["created"] == 1
    async with sf() as s:
        table = get_dynamic_table("employe", semantic)
        row = (await s.execute(select(table))).fetchone()
        assert str(row.hire_date) == "2019-03-01"


@pytest.mark.asyncio
async def test_import_records_unique_attribute_dedup(import_db):
    sf, semantic = import_db
    tool = ImportRecordsTool(semantic, sf)
    await tool.execute({
        "entity": "Employe",
        "records": [{"id_employe": "E1", "nom": "Alice"}],
    })
    result = await tool.execute({
        "entity": "Employe",
        "unique_attribute": "id_employe",
        "records": [
            {"id_employe": "E1", "nom": "Alice Bis"},   # doublon → skipped
            {"id_employe": "E2", "nom": "Bob"},          # nouveau
        ],
    })
    assert result.data["created"] == 1
    assert result.data["skipped_duplicates"] == 1

    async with sf() as s:
        table = get_dynamic_table("employe", semantic)
        rows = (await s.execute(select(table))).fetchall()
        assert len(rows) == 2
        # le doublon n'a pas écrasé la ligne existante
        alice = [r for r in rows if r.employee_id == "E1"][0]
        assert alice.nom == "Alice"


@pytest.mark.asyncio
async def test_import_records_row_error_does_not_block_batch(import_db):
    sf, semantic = import_db
    tool = ImportRecordsTool(semantic, sf)
    result = await tool.execute({
        "entity": "Employe",
        "records": [
            {"id_employe": "OK1", "nom": "Ok"},
            {"id_employe": "BAD", "nom": "Bad", "date_embauche": "pas-une-date"},
            {"id_employe": "OK2", "nom": "Ok2"},
        ],
    })
    assert result.data["created"] == 2
    assert result.data["error_count"] == 1
    assert result.data["errors"][0]["index"] == 1


@pytest.mark.asyncio
async def test_import_records_upsert_updates_duplicates(import_db):
    sf, semantic = import_db
    tool = ImportRecordsTool(semantic, sf)
    await tool.execute({
        "entity": "Employe",
        "records": [{"id_employe": "E1", "nom": "Alice", "date_embauche": "2020-01-15"}],
    })
    result = await tool.execute({
        "entity": "Employe",
        "unique_attribute": "id_employe",
        "on_conflict": "update",
        "records": [{"id_employe": "E1", "nom": "Alice Martin", "date_embauche": "2020-01-15"}],
    })
    assert result.data["updated"] == 1
    assert result.data["created"] == 0
    async with sf() as s:
        table = get_dynamic_table("employe", semantic)
        rows = (await s.execute(select(table))).fetchall()
        assert len(rows) == 1
        assert rows[0].nom == "Alice Martin"


@pytest.mark.asyncio
async def test_import_records_resolves_business_fk(import_db):
    """manager_id='E1' (code métier) est résolu en UUID après insert —
    y compris pour les auto-références dans le même batch."""
    sf, semantic = import_db
    tool = ImportRecordsTool(semantic, sf)
    result = await tool.execute({
        "entity": "Employe",
        "unique_attribute": "id_employe",
        "records": [
            # ordre volontairement inversé : le manager arrive après l'employé
            {"id_employe": "E2", "nom": "Bob", "manager_id": "E1"},
            {"id_employe": "E1", "nom": "Alice"},
        ],
    })
    assert result.status == "success"
    assert result.data["created"] == 2
    assert result.data["fk_resolved"] == 1

    async with sf() as s:
        table = get_dynamic_table("employe", semantic)
        rows = {r.employee_id: r for r in (await s.execute(select(table))).fetchall()}
        assert rows["E2"].manager_id == rows["E1"].id


@pytest.mark.asyncio
async def test_import_records_fk_unresolvable_is_error(import_db):
    sf, semantic = import_db
    tool = ImportRecordsTool(semantic, sf)
    result = await tool.execute({
        "entity": "Employe",
        "records": [
            {"id_employe": "E1", "nom": "Alice"},
            {"id_employe": "E2", "nom": "Bob", "manager_id": "INEXISTANT"},
        ],
    })
    assert result.data["created"] == 2  # les lignes sont créées…
    assert result.data["fk_resolved"] == 0
    assert result.data["error_count"] == 1  # …mais le lien est rapporté
    assert result.status == "error"


@pytest.mark.asyncio
async def test_import_records_rejects_bad_args(import_db):
    sf, semantic = import_db
    tool = ImportRecordsTool(semantic, sf)
    assert (await tool.execute({"entity": "Employe", "records": []})).status == "error"
    assert (await tool.execute({"entity": "Inconnu", "records": [{"a": 1}]})).status == "error"
    big = [{"nom": str(i)} for i in range(201)]
    assert (await tool.execute({"entity": "Employe", "records": big})).status == "error"

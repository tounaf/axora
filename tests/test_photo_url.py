"""AX-17 — photo de profil : _photo_url injecté dans les lignes + attach_file."""

import asyncio

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from axora.data.dynamic_models import build_dynamic_tables, metadata
from axora.data.mutation_engine import MutationEngine
from axora.data.query_engine import QueryEngine
from axora.files.models import ensure_files_tables
from axora.files.service import FileService, build_file_store
from axora.files.tools import AttachFileTool, ListAttachmentsTool
from axora.semantic.service import SemanticModelService

YAML_PATH = "src/axora/semantic/definitions/gestion_paroissiale.yaml"


@pytest_asyncio.fixture
async def env(tmp_path):
    semantic_service = SemanticModelService.from_yaml(YAML_PATH)
    build_dynamic_tables(semantic_service)
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    await ensure_files_tables(engine)
    async with engine.begin() as conn:
        await conn.run_sync(metadata.create_all)
    session_factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    mutation_engine = MutationEngine(semantic_service)

    async with session_factory() as session:
        async with session.begin():
            await mutation_engine.create_record(session, "Membre", {
                "nom": "Rakoto", "prenom": "Hasina", "sexe": "FEMME",
                "date_naissance": "1990-01-01", "statut_matrimonial": "CELIBATAIRE",
            })
    files = FileService(session_factory, build_file_store(tmp_path / "ws", project_id="p1"))
    yield session_factory, semantic_service, files
    await engine.dispose()


async def _membre_id(sf, semantic):
    from sqlalchemy import select
    from axora.data.dynamic_models import get_dynamic_table

    table_name = semantic.get_entity_details("Membre").storage.table
    table = get_dynamic_table(table_name, semantic)
    async with sf() as s:
        row = (await s.execute(select(table))).first()
        return str(row._mapping[table.c.id])


@pytest.mark.asyncio
async def test_photo_url_injected_for_linked_image(env):
    sf, semantic, files = env
    rid = await _membre_id(sf, semantic)

    img = await files.upload(filename="avatar1.jpeg", mime="image/jpeg",
                             data=b"\xff\xd8\xfffakejpeg", uploaded_by="u1", plan="pro")
    doc = await files.upload(filename="note.txt", mime="text/plain",
                             data=b"hello", uploaded_by="u1", plan="pro")
    await files.set_link(img["id"], "Membre", rid)
    await files.set_link(doc["id"], "Membre", rid)
    await asyncio.sleep(0.2)  # extraction background

    engine = QueryEngine(semantic)
    async with sf() as s:
        out = await engine.execute_query(s, "Membre", {})
    assert len(out) == 1
    url = out[0].get("_photo_url")
    assert url and f"/api/v1/files/{img['id']}/download?inline=1" == url

    # Sans image liée → pas de _photo_url
    await files.set_link(img["id"], None, None)
    async with sf() as s:
        out2 = await engine.execute_query(s, "Membre", {})
    assert "_photo_url" not in out2[0]


@pytest.mark.asyncio
async def test_photo_url_first_image_wins_and_query_page(env):
    sf, semantic, files = env
    rid = await _membre_id(sf, semantic)

    img1 = await files.upload(filename="a.png", mime="image/png",
                              data=b"\x89PNGfake", uploaded_by="u1", plan="pro")
    img2 = await files.upload(filename="b.png", mime="image/png",
                              data=b"\x89PNGfake2", uploaded_by="u1", plan="pro")
    await files.set_link(img1["id"], "Membre", rid)
    await files.set_link(img2["id"], "Membre", rid)

    engine = QueryEngine(semantic)
    async with sf() as s:
        page = await engine.query_page(s, "Membre")
    assert page["rows"][0]["_photo_url"].endswith(f"/api/v1/files/{img1['id']}/download?inline=1")


@pytest.mark.asyncio
async def test_attach_file_tool_link_by_filename_and_detach(env):
    sf, semantic, files = env
    rid = await _membre_id(sf, semantic)
    tool = AttachFileTool(files)

    await files.upload(filename="avatar1.jpeg", mime="image/jpeg",
                       data=b"\xff\xd8\xffx", uploaded_by="u1", plan="pro")

    # link par nom de fichier
    res = await tool.execute({"file": "avatar1.jpeg", "entity": "Membre", "record_id": rid})
    assert res.status == "success", res.error_message if hasattr(res, "error_message") else res
    assert res.data["entity"] == "Membre"
    assert res.data["record_id"] == rid
    assert "/download?inline=1" in res.data["url"]

    # list_attachments voit le lien + mime
    lst = await ListAttachmentsTool(files).execute({"entity": "Membre", "record_id": rid})
    assert lst.data["count"] == 1
    assert lst.data["files"][0]["mime"] == "image/jpeg"

    # détache (sans entity/record_id)
    res2 = await tool.execute({"file": "avatar1.jpeg"})
    assert res2.status == "success"
    assert res2.data["entity"] is None and res2.data["record_id"] is None

    # introuvable
    res3 = await tool.execute({"file": "nope.jpg", "entity": "Membre", "record_id": rid})
    assert res3.status == "error"

    # entity sans record_id → erreur
    res4 = await tool.execute({"file": "avatar1.jpeg", "entity": "Membre"})
    assert res4.status == "error"

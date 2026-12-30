"""AX-15 — FileService, extraction, quotas, read_file tool."""

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from axora.files.models import axora_files_table, ensure_files_tables
from axora.files.service import (
    FileError, FileQuotaExceeded, FileService, FileTooLarge, build_file_store,
)
from axora.files.tools import ReadFileTool


@pytest_asyncio.fixture
async def file_db(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/proj.db", echo=False)
    await ensure_files_tables(engine)
    session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    store = build_file_store(tmp_path / "ws", project_id="p1")
    yield FileService(session_factory, store)
    await engine.dispose()


def _csv() -> bytes:
    return "nom,montant\nAlice,100\nBob,250\n".encode()


@pytest.mark.asyncio
async def test_upload_csv_extracts_and_lists(file_db, tmp_path):
    meta = await file_db.upload(
        filename="ventes.csv", mime="text/csv", data=_csv(),
        uploaded_by="u1", plan="standard",
    )
    assert meta["filename"] == "ventes.csv"
    assert meta["extraction_status"] == "pending"

    # extraction is async — wait for it
    import asyncio
    for _ in range(50):
        infos = await file_db.get_extracted([meta["id"]])
        if infos[meta["id"]]["extraction_status"] != "pending":
            break
        await asyncio.sleep(0.05)
    info = infos[meta["id"]]
    assert info["extraction_status"] == "ok"
    assert "Alice" in info["extracted_text"]

    files = await file_db.list()
    assert len(files) == 1 and files[0]["id"] == meta["id"]
    assert await file_db.storage_used() == len(_csv())

    # download round-trip
    found = await file_db.get_bytes(meta["id"])
    assert found is not None and found[1] == _csv()


@pytest.mark.asyncio
async def test_upload_validation(file_db):
    # unsupported extension
    with pytest.raises(FileError):
        await file_db.upload(filename="virus.exe", mime="application/octet-stream",
                             data=b"MZ", uploaded_by=None, plan="standard")
    # magic bytes mismatch (fake pdf)
    with pytest.raises(FileError):
        await file_db.upload(filename="fake.pdf", mime="application/pdf",
                             data=b"not a pdf", uploaded_by=None, plan="standard")
    # too large for trial plan (5 Mo)
    big = b"x" * (5 * 1024 * 1024 + 1)
    with pytest.raises(FileTooLarge):
        await file_db.upload(filename="big.txt", mime="text/plain", data=big,
                             uploaded_by=None, plan="trial")


@pytest.mark.asyncio
async def test_quota_max_files(file_db):
    for i in range(3):
        await file_db.upload(filename=f"f{i}.txt", mime="text/plain",
                             data=b"hi", uploaded_by=None, plan="trial")
    # trial = 20 files, but simulate tiny quota via monkeypatch
    import axora.files.service as svc_mod
    orig = svc_mod.quota_for_plan
    svc_mod.quota_for_plan = lambda plan: {"max_file_bytes": 1000, "max_files": 3, "max_total_bytes": 100000}
    try:
        with pytest.raises(FileQuotaExceeded):
            await file_db.upload(filename="f4.txt", mime="text/plain",
                                 data=b"hi", uploaded_by=None, plan="trial")
    finally:
        svc_mod.quota_for_plan = orig


@pytest.mark.asyncio
async def test_read_file_tool(file_db):
    meta = await file_db.upload(filename="notes.txt", mime="text/plain",
                                data=b"ligne1\nligne2\n" * 100, uploaded_by=None,
                                plan="standard")
    import asyncio
    for _ in range(50):
        infos = await file_db.get_extracted([meta["id"]])
        if infos[meta["id"]]["extraction_status"] != "pending":
            break
        await asyncio.sleep(0.05)

    tool = ReadFileTool(file_db)
    # by filename substring
    res = await tool.execute({"file": "notes.txt", "limit": 50})
    assert res.status == "success"
    assert res.data["content"].startswith("ligne1")
    assert res.data["total_chars"] > 50

    # pagination
    res2 = await tool.execute({"file": meta["id"], "offset": 50, "limit": 50})
    assert res2.status == "success" and res2.data["offset"] == 50

    # unknown file
    res3 = await tool.execute({"file": "nope.xyz"})
    assert res3.status == "error" and res3.error_code == "FILE_NOT_FOUND"


@pytest.mark.asyncio
async def test_delete(file_db):
    meta = await file_db.upload(filename="a.txt", mime="text/plain",
                                data=b"x", uploaded_by=None, plan="standard")
    await file_db.delete(meta["id"])
    assert await file_db.get_meta(meta["id"]) is None
    assert await file_db.get_bytes(meta["id"]) is None


@pytest.mark.asyncio
async def test_record_link(file_db):
    """AX-16 V3 : liaison fichier ↔ enregistrement."""
    meta = await file_db.upload(
        filename="contrat.pdf", mime="application/pdf",
        data=b"%PDF-1.4 fake", uploaded_by=None, plan="standard",
        entity="Contact", record_id="rec-123",
    )
    assert meta["entity"] == "Contact" and meta["record_id"] == "rec-123"

    linked = await file_db.list(entity="Contact", record_id="rec-123")
    assert len(linked) == 1 and linked[0]["id"] == meta["id"]
    assert await file_db.list(entity="Contact", record_id="other") == []
    assert [f["id"] for f in await file_db.list(record_id="rec-123")] == [meta["id"]]

    # Détacher
    updated = await file_db.set_link(meta["id"], None, None)
    assert updated["entity"] is None and updated["record_id"] is None
    assert await file_db.list(entity="Contact", record_id="rec-123") == []

    # Re-attacher un fichier existant
    await file_db.set_link(meta["id"], "Projet", "proj-9")
    assert (await file_db.get_meta(meta["id"]))["record_id"] == "proj-9"


@pytest.mark.asyncio
async def test_list_attachments_tool(file_db):
    from axora.files.tools import ListAttachmentsTool
    tool = ListAttachmentsTool(file_db)
    await file_db.upload(filename="a.txt", mime="text/plain", data=b"x",
                         uploaded_by=None, plan="standard",
                         entity="Contact", record_id="r1")
    await file_db.upload(filename="b.txt", mime="text/plain", data=b"y",
                         uploaded_by=None, plan="standard")
    res = await tool.execute({"entity": "Contact", "record_id": "r1"})
    assert res.status == "success"
    assert res.data["count"] == 1
    assert res.data["files"][0]["filename"] == "a.txt"
    res_all = await tool.execute({})
    assert res_all.data["count"] == 2

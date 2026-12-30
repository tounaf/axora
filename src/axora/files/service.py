"""FileService — upload validation, quotas, metadata, extraction trigger.

One instance per project runtime (bound to the project DB session factory
+ that project's FileStore). Quotas come from the caller's billing plan.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from pathlib import Path
from typing import Any

from sqlalchemy import func, select

from axora.config import settings
from axora.files.extract import SUPPORTED_EXTENSIONS, extract_text
from axora.files.models import axora_files_table
from axora.files.store import FileStore, LocalFileStore, S3FileStore

logger = logging.getLogger("axora.files")


class FileError(Exception):
    pass


class FileTooLarge(FileError):
    pass


class FileQuotaExceeded(FileError):
    pass


class FileNotFound(FileError):
    pass


ALLOWED_MIME_PREFIXES = (
    "text/", "application/json", "application/pdf",
    "application/vnd.openxmlformats-officedocument",
    "application/vnd.ms-excel", "application/octet-stream",
    "image/",  # stored but extraction=unsupported until OCR lands
)

_MAGIC = {
    ".pdf": b"%PDF",
    ".docx": b"PK",
    ".xlsx": b"PK",
}


def _quotas() -> dict[str, dict[str, int]]:
    try:
        return json.loads(settings.FILE_QUOTAS_JSON)
    except Exception:  # noqa: BLE001
        return {}


def quota_for_plan(plan: str | None) -> dict[str, int]:
    q = _quotas()
    return q.get(plan or "", q.get("default", {
        "max_file_bytes": settings.FILE_MAX_BYTES,
        "max_files": 50,
        "max_total_bytes": 512 * 1024 * 1024,
    }))


def build_file_store(workspace_dir: Path, project_id: str | None = None) -> FileStore:
    """Provider-aware store. Local roots at <workspace>/files/."""
    if settings.FILE_STORAGE_PROVIDER == "s3":
        if not settings.FILE_S3_BUCKET:
            raise FileError("FILE_STORAGE_PROVIDER=s3 mais FILE_S3_BUCKET vide.")
        prefix = project_id or "workspace"
        return _PrefixedS3(settings.FILE_S3_BUCKET, prefix,
                           settings.FILE_S3_ENDPOINT, settings.FILE_S3_ACCESS_KEY,
                           settings.FILE_S3_SECRET_KEY, settings.FILE_S3_REGION)
    return LocalFileStore(Path(workspace_dir) / "files")


class _PrefixedS3:
    """S3FileStore wrapper that namespaces keys under a project prefix."""

    def __init__(self, bucket, prefix, endpoint, access_key, secret_key, region):
        from axora.files.store import S3FileStore
        self._inner = S3FileStore(bucket, endpoint, access_key, secret_key, region)
        self._prefix = prefix.strip("/")

    def _k(self, key: str) -> str:
        return f"{self._prefix}/{key}" if self._prefix else key

    async def put(self, key, data, content_type):
        await self._inner.put(self._k(key), data, content_type)

    async def get(self, key):
        return await self._inner.get(self._k(key))

    async def delete(self, key):
        await self._inner.delete(self._k(key))


class FileService:
    def __init__(self, session_factory, store: FileStore) -> None:
        self._session_factory = session_factory
        self._store = store

    # ---------- validation ----------

    @staticmethod
    def _ext(filename: str) -> str:
        return "." + filename.rsplit(".", 1)[-1].lower() if "." in filename else ""

    def _validate(self, filename: str, mime: str | None, data: bytes,
                  quota: dict[str, int]) -> str:
        ext = self._ext(filename)
        if ext not in SUPPORTED_EXTENSIONS and not (mime or "").startswith("image/"):
            raise FileError(
                f"Format non supporté « {ext or mime} » — acceptés: "
                + ", ".join(sorted(SUPPORTED_EXTENSIONS)) + ", images"
            )
        if mime and not mime.startswith(ALLOWED_MIME_PREFIXES):
            raise FileError(f"Type MIME non autorisé: {mime}")
        magic = _MAGIC.get(ext)
        if magic and not data.startswith(magic):
            raise FileError("Le contenu du fichier ne correspond pas à son extension.")
        if len(data) > quota["max_file_bytes"]:
            raise FileTooLarge(
                f"Fichier trop volumineux ({len(data) / 1e6:.1f} Mo > "
                f"{quota['max_file_bytes'] / 1e6:.0f} Mo pour votre plan)."
            )
        return ext

    # ---------- CRUD ----------

    async def upload(self, *, filename: str, mime: str | None, data: bytes,
                     uploaded_by: str | None, plan: str | None = None,
                     conversation_id: str | None = None,
                     entity: str | None = None, record_id: str | None = None) -> dict[str, Any]:
        quota = quota_for_plan(plan)
        filename = (filename or "fichier").strip()[:255] or "fichier"
        ext = self._validate(filename, mime, data, quota)
        file_id = str(uuid.uuid4())
        storage_key = file_id  # opaque — never the client filename

        async with self._session_factory() as session:
            count, total = (
                await session.execute(
                    select(func.count(), func.coalesce(func.sum(axora_files_table.c.size_bytes), 0))
                    .select_from(axora_files_table)
                )
            ).one()
            if count >= quota["max_files"]:
                raise FileQuotaExceeded(
                    f"Quota fichiers atteint ({quota['max_files']} fichiers max pour votre plan)."
                )
            if total + len(data) > quota["max_total_bytes"]:
                raise FileQuotaExceeded("Quota de stockage atteint pour votre plan.")

            await self._store.put(storage_key, data, mime or "application/octet-stream")
            await session.execute(
                axora_files_table.insert().values(
                    id=file_id, filename=filename, mime=mime or "application/octet-stream",
                    size_bytes=len(data), storage_key=storage_key,
                    extraction_status="pending", uploaded_by=uploaded_by,
                    conversation_id=conversation_id,
                    entity=entity, record_id=record_id,
                )
            )
            await session.commit()

        meta = await self.get_meta(file_id)
        assert meta is not None
        # Extraction en arrière-plan — jamais bloquante pour l'upload.
        asyncio.create_task(self._extract(file_id, filename, ext, data))
        return meta

    async def _extract(self, file_id: str, filename: str, ext: str, data: bytes) -> None:
        text, status = extract_text(filename, data)
        if text is not None:
            text = text[: settings.FILE_EXTRACT_MAX_CHARS]
        async with self._session_factory() as session:
            await session.execute(
                axora_files_table.update()
                .where(axora_files_table.c.id == file_id)
                .values(extracted_text=text, extraction_status=status)
            )
            await session.commit()

    @staticmethod
    def _row_to_meta(row: Any) -> dict[str, Any]:
        return {
            "id": row.id, "filename": row.filename, "mime": row.mime,
            "size_bytes": row.size_bytes, "extraction_status": row.extraction_status,
            "uploaded_by": row.uploaded_by, "conversation_id": row.conversation_id,
            "entity": getattr(row, "entity", None), "record_id": getattr(row, "record_id", None),
            "created_at": row.created_at.isoformat() if row.created_at else None,
        }

    async def list(self, limit: int = 100, entity: str | None = None,
                   record_id: str | None = None) -> list[dict[str, Any]]:
        async with self._session_factory() as session:
            stmt = select(axora_files_table).order_by(axora_files_table.c.created_at.desc()).limit(limit)
            if entity is not None:
                stmt = stmt.where(axora_files_table.c.entity == entity)
            if record_id is not None:
                stmt = stmt.where(axora_files_table.c.record_id == record_id)
            rows = (await session.execute(stmt)).all()
            return [self._row_to_meta(r) for r in rows]

    async def set_link(self, file_id: str, entity: str | None, record_id: str | None) -> dict[str, Any]:
        """Attache/détache un fichier existant à un enregistrement (None = détacher)."""
        async with self._session_factory() as session:
            res = await session.execute(
                axora_files_table.update()
                .where(axora_files_table.c.id == file_id)
                .values(entity=entity, record_id=record_id)
            )
            await session.commit()
            if res.rowcount == 0:
                raise FileNotFound("Fichier introuvable.")
        meta = await self.get_meta(file_id)
        assert meta is not None
        return meta

    async def get_meta(self, file_id: str) -> dict[str, Any] | None:
        async with self._session_factory() as session:
            row = (
                await session.execute(
                    select(axora_files_table).where(axora_files_table.c.id == file_id)
                )
            ).first()
            return self._row_to_meta(row) if row else None

    async def get_bytes(self, file_id: str) -> tuple[dict[str, Any], bytes] | None:
        async with self._session_factory() as session:
            row = (
                await session.execute(
                    select(axora_files_table).where(axora_files_table.c.id == file_id)
                )
            ).first()
            if row is None:
                return None
            data = await self._store.get(row.storage_key)
            if data is None:
                raise FileNotFound("Contenu introuvable dans le stockage.")
            return self._row_to_meta(row), data

    async def get_extracted(self, file_ids: list[str]) -> dict[str, dict[str, Any]]:
        """id → {filename, extracted_text, extraction_status} for prompt/tool use."""
        if not file_ids:
            return {}
        async with self._session_factory() as session:
            rows = (
                await session.execute(
                    select(
                        axora_files_table.c.id, axora_files_table.c.filename,
                        axora_files_table.c.extracted_text,
                        axora_files_table.c.extraction_status,
                        axora_files_table.c.size_bytes,
                    ).where(axora_files_table.c.id.in_(file_ids))
                )
            ).all()
            return {
                r.id: {
                    "filename": r.filename,
                    "extracted_text": r.extracted_text,
                    "extraction_status": r.extraction_status,
                    "size_bytes": r.size_bytes,
                }
                for r in rows
            }

    async def storage_used(self) -> int:
        async with self._session_factory() as session:
            total = (
                await session.execute(
                    select(func.coalesce(func.sum(axora_files_table.c.size_bytes), 0))
                )
            ).scalar()
            return int(total or 0)

    async def delete(self, file_id: str) -> None:
        async with self._session_factory() as session:
            row = (
                await session.execute(
                    select(axora_files_table).where(axora_files_table.c.id == file_id)
                )
            ).first()
            if row is None:
                raise FileNotFound("Fichier introuvable.")
            await session.execute(
                axora_files_table.delete().where(axora_files_table.c.id == file_id)
            )
            await session.commit()
        await self._store.delete(row.storage_key)

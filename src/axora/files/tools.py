"""read_file — agent tool to consult uploaded attachments (AX-15 F2).

Returns extracted text in bounded pages so big files never flood the
context window. The agent discovers filenames via the 'Files' prompt
section or from the user's message.
"""

from __future__ import annotations

from typing import Any

from axora.files.service import FileService
from axora.tools.interface import ToolResult


class ReadFileTool:
    def __init__(self, file_service: FileService, page_chars: int = 12000) -> None:
        self._files = file_service
        self._page = page_chars

    @property
    def name(self) -> str:
        return "read_file"

    @property
    def description(self) -> str:
        return (
            "Read an uploaded file (by filename or id) from the current workspace. "
            "Returns extracted text paginated — use offset/limit to browse large "
            "files. Works for PDF, Word, Excel, CSV and text files the user "
            "attached or that exist in this workspace."
        )

    @property
    def parameters_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "file": {
                    "type": "string",
                    "description": "Filename (e.g. 'ventes.csv') or file id.",
                },
                "offset": {
                    "type": "integer",
                    "description": "Character offset to start reading (default 0).",
                },
                "limit": {
                    "type": "integer",
                    "description": "Max characters to return (default 12000).",
                },
            },
            "required": ["file"],
        }

    async def execute(self, arguments: dict[str, Any]) -> ToolResult:
        ref = (arguments.get("file") or "").strip()
        if not ref:
            return ToolResult(status="error", error_code="MISSING_FILE",
                              message="file requis (nom ou id).")
        offset = max(0, int(arguments.get("offset") or 0))
        limit = min(self._page, max(500, int(arguments.get("limit") or self._page)))

        # Resolve by id first, then exact filename, then substring match.
        meta = await self._files.get_meta(ref)
        if meta is None:
            candidates = [f for f in await self._files.list(200)
                          if ref.lower() in (f["filename"] or "").lower()]
            if len(candidates) == 1:
                meta = await self._files.get_meta(candidates[0]["id"])
            elif len(candidates) > 1:
                return ToolResult(
                    status="error", error_code="AMBIGUOUS_FILE",
                    message="Plusieurs fichiers correspondent — précisez le nom exact.",
                    data={"matches": [c["filename"] for c in candidates[:10]]},
                )
        if meta is None:
            return ToolResult(status="error", error_code="FILE_NOT_FOUND",
                              message=f"Fichier « {ref} » introuvable dans cet espace.")

        extracted = await self._files.get_extracted([meta["id"]])
        info = extracted.get(meta["id"], {})
        status = info.get("extraction_status", "pending")
        text = info.get("extracted_text") or ""

        if status == "pending":
            return ToolResult(status="error", error_code="EXTRACTION_PENDING",
                              message="L'extraction du fichier est encore en cours — réessayez dans un instant.")
        if status == "unsupported":
            return ToolResult(status="error", error_code="UNSUPPORTED",
                              message=f"Format non extractible pour « {meta['filename']} ».")
        if status == "failed" or not text:
            return ToolResult(status="error", error_code="EXTRACTION_FAILED",
                              message="Impossible d'extraire le texte de ce fichier.")

        page = text[offset:offset + limit]
        return ToolResult(
            status="success",
            data={
                "file": meta["filename"],
                "file_id": meta["id"],
                "offset": offset,
                "returned_chars": len(page),
                "total_chars": len(text),
                "has_more": offset + len(page) < len(text),
                "content": page,
            },
        )


class ListAttachmentsTool:
    """AX-16 V3 — lists files in the workspace, optionally scoped to a
    business record (entity + record_id) so the agent can discover
    attachments linked to e.g. a Contact or a Project."""

    def __init__(self, file_service: FileService) -> None:
        self._files = file_service

    @property
    def name(self) -> str:
        return "list_attachments"

    @property
    def description(self) -> str:
        return (
            "List uploaded files in this workspace. Optionally filter by "
            "business record: pass entity (e.g. 'Contact') and record_id to "
            "see only files attached to that record. Returns file ids, "
            "filenames, sizes and extraction status — use read_file to read content."
        )

    @property
    def parameters_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "entity": {"type": "string", "description": "Entity name to scope attachments (optional)."},
                "record_id": {"type": "string", "description": "Record id to scope attachments (optional)."},
            },
            "required": [],
        }

    async def execute(self, arguments: dict[str, Any]) -> ToolResult:
        entity = (arguments.get("entity") or "").strip() or None
        record_id = (arguments.get("record_id") or "").strip() or None
        files = await self._files.list(entity=entity, record_id=record_id, limit=100)
        return ToolResult(
            status="success",
            data={
                "count": len(files),
                "files": [
                    {
                        "file_id": f["id"],
                        "filename": f["filename"],
                        "mime": f.get("mime"),
                        "size_bytes": f["size_bytes"],
                        "extraction_status": f["extraction_status"],
                        "entity": f.get("entity"),
                        "record_id": f.get("record_id"),
                        "url": f"/api/v1/files/{f['id']}/download?inline=1",
                    }
                    for f in files
                ],
            },
        )


class AttachFileTool:
    """AX-17 — links an uploaded file to a business record (or detaches it).

    This is what makes images 'belong' to a profile: once attached, the
    record's photo convention (_photo_url) and the record modal pick it up.
    """

    def __init__(self, file_service: FileService) -> None:
        self._files = file_service

    @property
    def name(self) -> str:
        return "attach_file"

    @property
    def description(self) -> str:
        return (
            "Attach an uploaded file (by file_id or filename) to a business "
            "record — e.g. set a profile photo on an employee/contact. Pass "
            "entity + record_id to link, or entity=null/record_id=null style "
            "(omit both) to detach. Images attached to a record are shown as "
            "its photo in views and in the record's attachments section."
        )

    @property
    def parameters_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "file": {
                    "type": "string",
                    "description": "File id or filename (e.g. 'avatar1.jpeg').",
                },
                "entity": {
                    "type": "string",
                    "description": "Entity name (e.g. 'Employe', 'Contact'). Omit with record_id to detach.",
                },
                "record_id": {
                    "type": "string",
                    "description": "Record id (UUID) to attach to. Omit with entity to detach.",
                },
            },
            "required": ["file"],
        }

    async def execute(self, arguments: dict[str, Any]) -> ToolResult:
        ref = (arguments.get("file") or "").strip()
        if not ref:
            return ToolResult(status="error", error_code="MISSING_FILE",
                              message="file requis (id ou nom).")

        entity = (arguments.get("entity") or "").strip() or None
        record_id = (arguments.get("record_id") or "").strip() or None
        if bool(entity) != bool(record_id):
            return ToolResult(status="error", error_code="INVALID_LINK",
                              message="entity et record_id doivent être fournis ensemble (ou aucun pour détacher).")

        # Résolution : id direct, sinon nom de fichier exact, sinon substring
        meta = await self._files.get_meta(ref)
        if meta is None:
            candidates = [f for f in await self._files.list(200)
                          if ref.lower() in (f["filename"] or "").lower()]
            if len(candidates) == 1:
                meta = await self._files.get_meta(candidates[0]["id"])
            elif len(candidates) > 1:
                return ToolResult(
                    status="error", error_code="AMBIGUOUS_FILE",
                    message="Plusieurs fichiers correspondent — précisez le nom exact ou l'id.",
                    data={"matches": [{"file_id": c["id"], "filename": c["filename"]} for c in candidates[:10]]},
                )
        if meta is None:
            return ToolResult(status="error", error_code="FILE_NOT_FOUND",
                              message=f"Fichier « {ref} » introuvable dans cet espace.")

        try:
            updated = await self._files.set_link(meta["id"], entity, record_id)
        except Exception as exc:
            return ToolResult(status="error", error_code="LINK_FAILED", message=str(exc)[:300])

        return ToolResult(
            status="success",
            data={
                "file_id": updated["id"],
                "filename": updated["filename"],
                "mime": updated.get("mime"),
                "entity": updated.get("entity"),
                "record_id": updated.get("record_id"),
                "url": f"/api/v1/files/{updated['id']}/download?inline=1",
            },
            message=(
                f"« {updated['filename']} » "
                + (f"attaché à {entity} ({record_id[:8]}…)." if entity else "détaché.")
            ),
        )

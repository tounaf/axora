"""import_records — bulk creation tool (AX-16 suite AX-15).

One tool call imports a whole list of records — essential for CSV/file
imports where create_record (1 row per call) would exceed the agent
iteration budget. Each row is validated by MutationEngine; failures are
collected per-row (savepoints) so one bad row never blocks the batch.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import select

from axora.data.dynamic_models import DynamicSchema, get_dynamic_table
from axora.data.mutation_engine import MutationEngine
from axora.semantic.service import SemanticModelService
from axora.tools.interface import ToolResult

MAX_BATCH = 200


class ImportRecordsTool:
    def __init__(self, semantic_service: SemanticModelService, session_factory,
                 schema: DynamicSchema | None = None) -> None:
        self._semantic = semantic_service
        self._session_factory = session_factory
        self._schema = schema
        self._engine = MutationEngine(semantic_service, schema)

    @property
    def name(self) -> str:
        return "import_records"

    @property
    def description(self) -> str:
        return (
            "Import multiple records of the same entity in ONE call — use this "
            "for CSV/file imports instead of calling create_record repeatedly. "
            "Each row is validated by business rules; rows that fail are "
            "reported individually without blocking the others. Optionally "
            "provide unique_attribute (e.g. 'id_employe') to skip rows whose "
            "value already exists in the database (idempotent re-import)."
        )

    @property
    def parameters_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "entity": {
                    "type": "string",
                    "description": "Canonical entity name (e.g. 'Employe', 'Contact').",
                },
                "records": {
                    "type": "array",
                    "description": f"List of records (max {MAX_BATCH}), each a dict of attribute key-value pairs.",
                    "items": {"type": "object"},
                },
                "unique_attribute": {
                    "type": "string",
                    "description": "Optional attribute used for dedup — rows whose value already exists are skipped.",
                },
            },
            "required": ["entity", "records"],
        }

    async def execute(self, arguments: dict[str, Any]) -> ToolResult:
        entity = arguments.get("entity")
        records = arguments.get("records")
        unique_attr = (arguments.get("unique_attribute") or "").strip() or None

        if not entity or not isinstance(records, list) or not records:
            return ToolResult(status="error", error_code="INVALID_ARGUMENTS",
                              message="'entity' et 'records' (liste non vide) sont requis.")
        if len(records) > MAX_BATCH:
            return ToolResult(status="error", error_code="BATCH_TOO_LARGE",
                              message=f"Maximum {MAX_BATCH} enregistrements par appel — découpez en plusieurs imports.")

        entity_def = self._semantic.get_entity_details(entity)
        if entity_def is None:
            return ToolResult(status="error", error_code="UNKNOWN_ENTITY",
                              message=f"Entité « {entity} » inconnue.")

        # Déduplication : valeurs déjà présentes pour l'attribut unique
        existing: set[str] = set()
        if unique_attr:
            attr_def = entity_def.attributes.get(unique_attr)
            if attr_def is not None:
                col = attr_def.column
                table_obj = get_dynamic_table(entity_def.storage.table, self._semantic, self._schema)
                async with self._session_factory() as session:
                    rows = (await session.execute(select(table_obj.c[col]))).all()
                    existing = {str(r[0]) for r in rows if r[0] is not None}

        created = 0
        skipped = 0
        errors: list[dict[str, Any]] = []
        created_ids: list[str] = []

        async with self._session_factory() as session:
            for idx, payload in enumerate(records):
                if not isinstance(payload, dict):
                    errors.append({"index": idx, "error": "payload must be an object"})
                    continue
                # Dédup sur la valeur brute de l'attribut
                if unique_attr and unique_attr in entity_def.attributes:
                    dup_val = payload.get(unique_attr)
                    col_name = entity_def.attributes[unique_attr].column
                    if dup_val is None and col_name in payload:
                        dup_val = payload[col_name]
                    if dup_val is not None and str(dup_val) in existing:
                        skipped += 1
                        continue
                try:
                    async with session.begin_nested():  # SAVEPOINT par ligne
                        record = await self._engine.create_record(session, entity, payload)
                    created += 1
                    rid = record.get(entity_def.storage.id) or record.get("id")
                    if rid:
                        created_ids.append(str(rid))
                    if unique_attr:
                        attr_def = entity_def.attributes.get(unique_attr)
                        if attr_def:
                            val = payload.get(unique_attr, payload.get(attr_def.column))
                            if val is not None:
                                existing.add(str(val))
                except Exception as exc:
                    errors.append({"index": idx, "error": str(exc)[:300]})
            await session.commit()

        return ToolResult(
            # error seulement si des lignes ont échoué — un import 100 %
            # doublons (réimport idempotent) est un succès.
            status="error" if errors else "success",
            data={
                "entity": entity,
                "created": created,
                "skipped_duplicates": skipped,
                "errors": errors[:20],
                "error_count": len(errors),
                "created_ids": created_ids[:50],
            },
            message=(
                f"Import terminé : {created} créé(s), {skipped} doublon(s) ignoré(s), "
                f"{len(errors)} erreur(s)."
            ),
        )

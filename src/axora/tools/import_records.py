"""import_records — bulk creation/upsert tool.

One tool call imports a whole list of records — essential for CSV/file
imports where create_record (1 row per call) would exceed the agent
iteration budget. Each row is validated by MutationEngine; failures are
collected per-row (savepoints) so one bad row never blocks the batch.

Intelligence:
- `on_conflict="update"` turns duplicates into updates (upsert).
- Business keys in FK columns (e.g. manager_id="EMP001") are resolved
  automatically against the target entity's attributes — no internal
  UUIDs needed. Resolution runs AFTER all rows are written, so
  self-referencing hierarchies work regardless of row order.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import or_, select, update

from axora.data.dynamic_models import DynamicSchema, get_dynamic_table
from axora.data.mutation_engine import MutationEngine
from axora.semantic.service import SemanticModelService
from axora.tools.interface import ToolResult

MAX_BATCH = 200


def _is_uuid(value: Any) -> bool:
    try:
        uuid.UUID(str(value))
        return True
    except (ValueError, AttributeError, TypeError):
        return False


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
            "provide unique_attribute (e.g. 'id_employe') to deduplicate: "
            "duplicates are skipped by default, or UPDATED when "
            "on_conflict='update' (upsert). Foreign-key fields accept "
            "business codes (e.g. manager_id='EMP001') — they are resolved "
            "automatically against the target entity."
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
                    "description": "Optional attribute used for dedup — rows whose value already exists are skipped (or updated with on_conflict='update').",
                },
                "on_conflict": {
                    "type": "string",
                    "enum": ["skip", "update"],
                    "description": "What to do when a row's unique_attribute value already exists: 'skip' (default) or 'update' (upsert).",
                },
            },
            "required": ["entity", "records"],
        }

    # -- FK helpers ---------------------------------------------------------

    def _fk_columns(self, entity_def) -> dict[str, Any]:
        """FK column name -> (target entity_def, target pk column)."""
        fks: dict[str, Any] = {}
        for rel_name, rel_def in entity_def.relationships.items():
            if rel_def.cardinality not in ("many-to-one", "one-to-one"):
                continue
            target = self._semantic.get_entity_details(rel_def.target)
            if target is None:
                continue
            candidates = (rel_def.column,) if rel_def.column else (
                f"{target.storage.table}_id", f"{rel_name}_id",
            )
            table_obj = get_dynamic_table(entity_def.storage.table, self._semantic, self._schema)
            for col in candidates:
                if col in table_obj.c:
                    fks[col] = (target, target.storage.id)
                    break
        return fks

    async def _resolve_fk(self, session, target_def, target_pk_col: str,
                          value: Any) -> uuid.UUID | Any | None:
        """Resolve a business value to the target record PK.

        Matches against the target PK (for string/number ids) and all its
        string/number attribute columns. Exactly one match required.
        """
        table_obj = get_dynamic_table(target_def.storage.table, self._semantic, self._schema)
        pk_col = table_obj.c[target_pk_col]

        # Candidats : PK (seulement si le type est compatible avec la valeur)
        # + colonnes d'attributs texte/nombre
        conds = []
        if target_def.storage.id_type != "uuid" or _is_uuid(value):
            conds.append(pk_col == value)
        for attr_def in target_def.attributes.values():
            if attr_def.column not in table_obj.c:
                continue
            if attr_def.type in ("string", "text"):
                conds.append(table_obj.c[attr_def.column] == str(value))
            elif attr_def.type == "number":
                try:
                    conds.append(table_obj.c[attr_def.column] == float(value))
                except (TypeError, ValueError):
                    pass
        if not conds:
            return None
        stmt = select(pk_col).where(or_(*conds)).distinct()
        rows = (await session.execute(stmt)).all()
        if len(rows) == 1:
            return rows[0][0]
        return None if not rows else "AMBIGUOUS"

    # -- main ---------------------------------------------------------------

    async def execute(self, arguments: dict[str, Any]) -> ToolResult:
        entity = arguments.get("entity")
        records = arguments.get("records")
        unique_attr = (arguments.get("unique_attribute") or "").strip() or None
        on_conflict = arguments.get("on_conflict") or "skip"
        if on_conflict not in ("skip", "update"):
            on_conflict = "skip"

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

        pk_col = entity_def.storage.id
        table_obj = get_dynamic_table(entity_def.storage.table, self._semantic, self._schema)
        fk_cols = self._fk_columns(entity_def)

        # Index existant : valeur_attribut_unique -> pk (pour dedup/upsert)
        existing: dict[str, Any] = {}
        unique_col = None
        if unique_attr and unique_attr in entity_def.attributes:
            unique_col = entity_def.attributes[unique_attr].column
            async with self._session_factory() as session:
                rows = (await session.execute(
                    select(table_obj.c[unique_col], table_obj.c[pk_col])
                )).all()
                existing = {str(r[0]): r[1] for r in rows if r[0] is not None}

        def _uniq_value(payload: dict) -> Any:
            if not unique_col:
                return None
            v = payload.get(unique_attr)
            if v is None:
                v = payload.get(unique_col)
            return None if v is None else str(v)

        created = 0
        updated = 0
        skipped = 0
        errors: list[dict[str, Any]] = []
        created_ids: list[str] = []
        # FK différées : (pk de la ligne, colonne FK, valeur métier, index payload)
        pending_fks: list[tuple[Any, str, Any, int]] = []

        async with self._session_factory() as session:
            for idx, payload in enumerate(records):
                if not isinstance(payload, dict):
                    errors.append({"index": idx, "error": "payload must be an object"})
                    continue

                # Extraire les FK à valeur métier (non-UUID) → résolution après insert
                data = dict(payload)
                row_fks: list[tuple[str, Any]] = []
                for fk_col, (tgt, tgt_pk) in fk_cols.items():
                    if fk_col in data:
                        v = data.pop(fk_col)
                        if v is not None and v != "" and not _is_uuid(v):
                            row_fks.append((fk_col, v))
                        elif v is not None:
                            data[fk_col] = v  # UUID déjà valide → direct

                try:
                    async with session.begin_nested():  # SAVEPOINT par ligne
                        dup_pk = existing.get(_uniq_value(payload) or "")
                        if dup_pk is not None and unique_col:
                            if on_conflict == "update":
                                record = await self._engine.update_record(
                                    session, entity, dup_pk, data)
                                updated += 1
                            else:
                                skipped += 1
                                continue
                        else:
                            record = await self._engine.create_record(session, entity, data)
                            created += 1
                            rid = record.get(pk_col) or record.get("id")
                            if rid:
                                created_ids.append(str(rid))
                            if unique_col:
                                uv = _uniq_value(payload)
                                if uv is not None:
                                    existing[uv] = rid
                    # FK métier : la ligne existe maintenant → résolution post-loop
                    row_pk = dup_pk if (dup_pk is not None and on_conflict == "update") else (
                        record.get(pk_col) or record.get("id"))
                    for fk_col, val in row_fks:
                        pending_fks.append((row_pk, fk_col, val, idx))
                except Exception as exc:
                    errors.append({"index": idx, "error": str(exc)[:300]})

            # Passe 2 : résolution des FK métier → UUID cibles
            fk_resolved = 0
            for row_pk, fk_col, val, idx in pending_fks:
                tgt, tgt_pk = fk_cols[fk_col]
                try:
                    resolved = await self._resolve_fk(session, tgt, tgt_pk, val)
                    if resolved in (None, "AMBIGUOUS"):
                        errors.append({
                            "index": idx, "fk": fk_col, "value": str(val)[:80],
                            "error": "cible introuvable ou ambiguë" if resolved is None
                                     else "plusieurs cibles correspondent",
                        })
                        continue
                    await session.execute(
                        update(table_obj).where(table_obj.c[pk_col] == row_pk)
                        .values(**{fk_col: resolved})
                    )
                    fk_resolved += 1
                except Exception as exc:
                    errors.append({"index": idx, "fk": fk_col,
                                   "error": str(exc)[:300]})

            await session.commit()

        return ToolResult(
            # error seulement si des lignes ont échoué — un import 100 %
            # doublons (réimport idempotent) est un succès.
            status="error" if errors else "success",
            data={
                "entity": entity,
                "created": created,
                "updated": updated,
                "skipped_duplicates": skipped,
                "fk_resolved": fk_resolved,
                "errors": errors[:20],
                "error_count": len(errors),
                "created_ids": created_ids[:50],
            },
            message=(
                f"Import terminé : {created} créé(s), {updated} mis à jour, "
                f"{skipped} doublon(s) ignoré(s), {fk_resolved} lien(s) résolu(s), "
                f"{len(errors)} erreur(s)."
            ),
        )

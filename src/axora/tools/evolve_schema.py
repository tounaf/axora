"""AX-10b — Évolution du schéma à l'intention de l'utilisateur.

Permet à l'agent d'ajouter des entités, attributs ou relations à un
manifeste existant (profil 3 "from scratch"), avec :
- migration **additive uniquement** (aucune suppression ni changement de type)
- versioning du manifeste (sauvegarde dans `<nom>.versions/`)
- application immédiate au schéma DB via DynamicSchemaMigrator
- garde-fou : refusé tant que `SCHEMA_EVOLUTION_ENABLED` est faux
"""

from __future__ import annotations

import copy
import logging
import re
import shutil
from pathlib import Path
from typing import Any

import yaml

from axora.config import settings
from axora.semantic.models import SemanticModel
from axora.semantic.service import SemanticModelService
from axora.tools.design_model import DesignModelTool
from axora.tools.interface import ToolResult

logger = logging.getLogger("axora.tools.evolve_schema")


def _bump_version(version: str) -> str:
    match = re.match(r"^(\d+)\.(\d+)", version or "0.0")
    if not match:
        return "1.1"
    major, minor = int(match.group(1)), int(match.group(2))
    return f"{major}.{minor + 1}"


class EvolveSchemaTool:
    """Applies an additive delta to the semantic manifest and the DB schema."""

    def __init__(self, semantic_service: SemanticModelService | None = None,
                 db_engine: Any = None, schema: Any = None,
                 workspace_dir: Path | None = None,
                 default_manifest_path: Path | None = None,
                 schema_evolution_enabled: bool | None = None) -> None:
        self._semantic_service = semantic_service
        self._db_engine = db_engine
        self._schema = schema
        self._workspace_dir = workspace_dir
        self._default_manifest_path = default_manifest_path
        self._evolution_enabled = schema_evolution_enabled

    @property
    def name(self) -> str:
        return "evolve_schema"

    @property
    def description(self) -> str:
        return (
            "Evolve the semantic model when the user asks for a new capability "
            "that is not tracked yet (e.g. 'add scholarship tracking'). "
            "Accepts 'changes' with optional 'add_entities', 'add_attributes' "
            "({Entity: {attr: {column,type,description?}}}) and 'add_relationships' "
            "({Entity: {rel: {target,cardinality,column?}}}). Attribute types: "
            "string, text, integer, number, boolean, date, datetime. "
            "Cardinality values use hyphens: one-to-one, one-to-many, "
            "many-to-one, many-to-many. Do NOT pass manifest_path — the "
            "active project manifest is used automatically. Additive only — "
            "removals and type changes are rejected. The manifest is versioned "
            "and the database schema is migrated immediately. Describe the change "
            "to the user in business terms and get explicit confirmation first."
        )

    @property
    def parameters_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "changes": {
                    "type": "object",
                    "description": (
                        "Delta to apply: add_entities (dict of new entities), "
                        "add_attributes ({EntityName: {attrName: {column,type}}}), "
                        "add_relationships ({EntityName: {relName: {target,cardinality,column?}}})."
                    ),
                },
                "manifest_path": {
                    "type": "string",
                    "description": "Leave empty — the active project manifest is resolved automatically.",
                },
                "apply_to_db": {
                    "type": "boolean",
                    "description": "Apply the schema migration to the database (default true).",
                },
                "confirmed": {
                    "type": "boolean",
                    "description": "Must be true only after the user explicitly confirmed the proposed schema change in business terms.",
                },
            },
            "required": ["changes"],
        }

    async def execute(self, arguments: dict[str, Any]) -> ToolResult:
        evolution_enabled = (
            self._evolution_enabled
            if self._evolution_enabled is not None
            else settings.SCHEMA_EVOLUTION_ENABLED
        )
        if not evolution_enabled:
            return ToolResult(
                status="error",
                error_code="SCHEMA_EVOLUTION_DISABLED",
                message=(
                    "Schema evolution is disabled for this installation. "
                    "It is only allowed on from-scratch deployments or with "
                    "explicit opt-in (SCHEMA_EVOLUTION_ENABLED=true)."
                ),
            )

        if arguments.get("confirmed") is not True:
            return ToolResult(
                status="error",
                error_code="CONFIRMATION_REQUIRED",
                message=(
                    "Schema evolution requires explicit user confirmation. "
                    "Describe the change in business terms, get a clear yes, "
                    "then retry with confirmed=true."
                ),
            )
        changes = arguments.get("changes")
        if not isinstance(changes, dict) or not changes:
            return ToolResult(status="error", error_code="EMPTY_CHANGES",
                              message="'changes' must be a non-empty dict of additions.")

        default_manifest = (
            self._default_manifest_path or settings.SEMANTIC_MODEL_PATH
        )
        manifest_path = Path(
            arguments.get("manifest_path") or default_manifest
        ).expanduser()
        # Tolérance de chemin : l'agent peut passer un chemin relatif au
        # repo (ex. data/orgs/<org>/<projet>/manifest.yaml) alors que le
        # runtime s'attend à workspace_dir/<path>. On essaie dans l'ordre :
        # tel quel (cwd/absolu) → sous workspace_dir → défaut du runtime.
        candidates = [manifest_path]
        if self._workspace_dir is not None and not manifest_path.is_absolute():
            candidates.append(self._workspace_dir / manifest_path)
        candidates.append(Path(default_manifest).expanduser())
        resolved = next((c for c in candidates if c.is_file()), None)
        if resolved is None:
            return ToolResult(status="error", error_code="MANIFEST_NOT_FOUND",
                              message=(
                                  f"Manifest introuvable : {manifest_path}. "
                                  "Ne passez pas manifest_path — le manifeste "
                                  "actif du projet est utilisé par défaut."
                              ))
        manifest_path = resolved

        raw = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
        model_dict = raw.get("model", raw) if isinstance(raw, dict) else {}
        entities = model_dict.get("entities") or {}

        # Normalisation tolérante : les LLM écrivent souvent 'many_to_one'
        # au lieu de 'many-to-one' — on corrige avant validation.
        def _norm_changes(obj: Any) -> Any:
            if isinstance(obj, dict):
                return {
                    k: (v.replace("_", "-") if k == "cardinality" and isinstance(v, str)
                        else _norm_changes(v))
                    for k, v in obj.items()
                }
            if isinstance(obj, list):
                return [_norm_changes(v) for v in obj]
            return obj

        merged = copy.deepcopy(model_dict)
        merged_entities = merged.setdefault("entities", {})
        rejections: list[str] = []
        changes = _norm_changes(changes)

        # --- add_entities ---
        for name, entity in (changes.get("add_entities") or {}).items():
            if name in merged_entities:
                rejections.append(f"entity '{name}' already exists")
                continue
            merged_entities[name] = entity

        # --- add_attributes ---
        for entity_name, attrs in (changes.get("add_attributes") or {}).items():
            target = merged_entities.get(entity_name)
            if target is None:
                rejections.append(f"add_attributes: unknown entity '{entity_name}'")
                continue
            existing = target.setdefault("attributes", {})
            for attr_name, attr_def in (attrs or {}).items():
                if attr_name in existing:
                    rejections.append(f"{entity_name}.{attr_name} already exists")
                    continue
                existing[attr_name] = attr_def

        # --- add_relationships ---
        for entity_name, rels in (changes.get("add_relationships") or {}).items():
            target = merged_entities.get(entity_name)
            if target is None:
                rejections.append(f"add_relationships: unknown entity '{entity_name}'")
                continue
            existing = target.setdefault("relationships", {})
            for rel_name, rel_def in (rels or {}).items():
                if rel_name in existing:
                    rejections.append(f"{entity_name}.{rel_name} already exists")
                    continue
                existing[rel_name] = rel_def

        if rejections:
            return ToolResult(
                status="error",
                error_code="NON_ADDITIVE_OR_DUPLICATE",
                message="Evolution rejected (additive only): " + "; ".join(rejections[:10]),
                data={"rejections": rejections},
            )

        # Validate the merged model via design_model (single source of truth)
        check = await DesignModelTool().execute({"manifest": merged})
        if check.status != "success":
            return ToolResult(
                status="error",
                error_code="MERGED_MANIFEST_INVALID",
                message=f"Merged manifest is invalid: {check.message}",
                data=check.data,
            )

        new_model = SemanticModel(**merged)
        old_version = str(model_dict.get("version", "0.0"))
        new_version = _bump_version(old_version)
        merged["version"] = new_version

        # Versioning: backup current manifest into <name>.versions/
        versions_dir = manifest_path.parent / f"{manifest_path.stem}.versions"
        versions_dir.mkdir(parents=True, exist_ok=True)
        backup = versions_dir / f"{manifest_path.stem}-v{old_version}.yaml"
        if not backup.exists():
            shutil.copy2(manifest_path, backup)

        manifest_path.write_text(
            yaml.safe_dump({"model": merged}, allow_unicode=True, sort_keys=False),
            encoding="utf-8",
        )

        # Apply to DB schema
        applied = None
        if arguments.get("apply_to_db", True):
            try:
                from axora.data.database import engine as default_engine
                from axora.data.migrations import DynamicSchemaMigrator

                service = SemanticModelService(new_model)
                migrator = DynamicSchemaMigrator(
                    service, db_engine=self._db_engine or default_engine, schema=self._schema
                )
                applied = await migrator.run_migrations()
            except Exception as exc:
                logger.exception("evolve_schema: DB migration failed")
                return ToolResult(
                    status="error",
                    error_code="DB_MIGRATION_FAILED",
                    message=(
                        f"Manifest updated to v{new_version} but DB migration failed: {exc}. "
                        f"Backup at {backup}."
                    ),
                    data={"manifest_version": new_version, "backup": str(backup)},
                )

        # Hot-reload the in-memory semantic service so the running agent
        # sees the new entities without a restart.
        reloaded = False
        if self._semantic_service is not None:
            try:
                self._semantic_service.reload(manifest_path)
                if self._schema is not None:
                    self._schema.build(self._semantic_service)
                else:
                    from axora.data.dynamic_models import build_dynamic_tables
                    build_dynamic_tables(self._semantic_service)
                reloaded = True
            except Exception as exc:
                logger.warning("evolve_schema: semantic service reload failed: %s", exc)

        return ToolResult(
            status="success",
            data={
                "manifest_path": str(manifest_path),
                "version": new_version,
                "previous_version": old_version,
                "backup": str(backup),
                "entities": check.data.get("entities") if check.data else None,
                "applied": applied,
                "reloaded": reloaded,
            },
            message=(
                f"Modèle enrichi : v{old_version} → v{new_version}. "
                f"{len(merged_entities)} entité(s) au total."
                + (f" Schéma DB migré ({len(applied['created_tables'])} tables créées)."
                   if applied else "")
            ),
        )

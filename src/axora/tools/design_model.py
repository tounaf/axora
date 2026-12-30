"""AX-10a — Outil de conception de modèle sémantique.

L'agent propose un manifeste candidat (entités, attributs, relations) issu
de l'entretien avec l'utilisateur. L'outil le valide contre le schéma
`SemanticModel` + les capacités réelles du migrateur, et retourne un
résumé **métier** (jamais le YAML brut). `save_path` permet de persister
le manifeste validé pour `install-postgres --from-scratch`.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from axora.semantic.models import SemanticModel
from axora.semantic.service import SemanticModelService
from axora.tools.interface import ToolResult

logger = logging.getLogger("axora.tools.design_model")

# Types supportés par data/dynamic_models.py::_column_type
_SUPPORTED_TYPES = {
    "uuid", "guid", "integer", "int", "number", "numeric", "float",
    "decimal", "boolean", "bool", "date", "datetime", "timestamp",
    "text", "string",
}
_CARDINALITIES = {"one-to-one", "one-to-many", "many-to-one", "many-to-many"}


class DesignModelTool:
    """Validates a candidate semantic manifest and optionally saves it."""

    def __init__(self, workspace_dir: Path | None = None) -> None:
        # Relative save_path resolves inside the tenant workspace so
        # manifests never leak across accounts or pollute the repo root.
        self._workspace_dir = workspace_dir

    @property
    def name(self) -> str:
        return "design_model"

    @property
    def description(self) -> str:
        return (
            "Design or validate a semantic model manifest for a from-scratch "
            "installation (profile 3: no existing database). Provide the full "
            "model as a dict under 'manifest' (entities with storage, "
            "attributes, synonyms, relationships). Returns a business-level "
            "summary and validation errors — never expose raw YAML to the user. "
            "Use 'save_path' to persist a validated manifest for "
            "install-postgres --from-scratch."
        )

    @property
    def parameters_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "manifest": {
                    "type": "object",
                    "description": (
                        "Semantic model content: {name, version, description, "
                        "entities: {Name: {description, storage:{table,id,id_type}, "
                        "attributes:{attr:{column,type,description?}}, synonyms:[], "
                        "relationships:{rel:{target,cardinality,column?}}}}}. "
                        "A wrapper {'model': {...}} is also accepted."
                    ),
                },
                "save_path": {
                    "type": "string",
                    "description": "Optional file path to write the validated manifest as YAML.",
                },
                "confirmed": {
                    "type": "boolean",
                    "description": "Must be true only after the user explicitly confirmed the proposed model in business terms.",
                },
            },
            "required": ["manifest"],
        }

    async def execute(self, arguments: dict[str, Any]) -> ToolResult:
        manifest_arg = arguments.get("manifest")
        if manifest_arg is None:
            return ToolResult(status="error", error_code="MISSING_MANIFEST",
                              message="The 'manifest' parameter is required.")

        # Accept a YAML/JSON string or a dict (with optional 'model' wrapper)
        if isinstance(manifest_arg, str):
            try:
                manifest_arg = yaml.safe_load(manifest_arg)
            except yaml.YAMLError as exc:
                return ToolResult(status="error", error_code="INVALID_MANIFEST_SYNTAX",
                                  message=f"Manifest string is not valid YAML/JSON: {exc}")
        if not isinstance(manifest_arg, dict):
            return ToolResult(status="error", error_code="INVALID_MANIFEST",
                              message="'manifest' must be a dict or a YAML string.")

        model_dict = manifest_arg.get("model", manifest_arg) if "model" in manifest_arg else manifest_arg
        if not isinstance(model_dict, dict):
            return ToolResult(status="error", error_code="INVALID_MANIFEST",
                              message="Manifest 'model' section must be an object.")

        try:
            model = SemanticModel(**model_dict)
        except ValidationError as exc:
            return ToolResult(
                status="error",
                error_code="MANIFEST_VALIDATION_FAILED",
                message=f"Manifest does not match the semantic model schema: {exc.errors()[:5]}",
            )

        # Cross-field validation beyond pydantic
        errors: list[str] = []
        entity_names = set(model.entities.keys())
        for name, entity in model.entities.items():
            for attr_name, attr in entity.attributes.items():
                if attr.type.lower() not in _SUPPORTED_TYPES:
                    errors.append(f"{name}.{attr_name}: unsupported type '{attr.type}'")
            for rel_name, rel in entity.relationships.items():
                if rel.target not in entity_names:
                    errors.append(f"{name}.{rel_name}: unknown target entity '{rel.target}'")
                if rel.cardinality not in _CARDINALITIES:
                    errors.append(f"{name}.{rel_name}: invalid cardinality '{rel.cardinality}'")
        if errors:
            return ToolResult(
                status="error",
                error_code="MANIFEST_SEMANTIC_ERRORS",
                message="Manifest semantic errors: " + "; ".join(errors[:10]),
                data={"errors": errors},
            )

        # Business-level summary (no raw YAML, no table/column jargon)
        service = SemanticModelService(model)
        summary_entities = []
        for overview in service.get_entities_overview():
            entity = model.entities[overview.name]
            summary_entities.append({
                "name": overview.name,
                "label": overview.label,
                "description": overview.description,
                "synonyms": overview.synonyms,
                "attributes": sorted(entity.attributes.keys()),
                "relationships": {
                    rel: {"target": r.target, "cardinality": r.cardinality}
                    for rel, r in entity.relationships.items()
                },
            })

        saved_to = None
        save_path = arguments.get("save_path")
        if save_path and arguments.get("confirmed") is not True:
            return ToolResult(
                status="error",
                error_code="CONFIRMATION_REQUIRED",
                message=(
                    "Saving the manifest requires explicit user confirmation. "
                    "Present the business summary first, get a clear yes, then "
                    "retry with confirmed=true."
                ),
            )
        if save_path:
            try:
                target = Path(save_path).expanduser()
                if not target.is_absolute() and self._workspace_dir is not None:
                    target = self._workspace_dir / target
                target.parent.mkdir(parents=True, exist_ok=True)
                payload = {"model": model.model_dump(mode="json")}
                target.write_text(yaml.safe_dump(payload, allow_unicode=True, sort_keys=False),
                                  encoding="utf-8")
                saved_to = str(target)
            except OSError as exc:
                return ToolResult(status="error", error_code="SAVE_FAILED",
                                  message=f"Could not write manifest to '{save_path}': {exc}")

        return ToolResult(
            status="success",
            data={
                "valid": True,
                "model_name": model.name,
                "version": model.version,
                "entity_count": len(model.entities),
                "entities": summary_entities,
                "saved_to": saved_to,
            },
            message=(
                f"Manifest valid: {len(model.entities)} entities "
                f"({', '.join(model.entities.keys())})."
                + (f" Saved to {saved_to}." if saved_to else "")
            ),
        )

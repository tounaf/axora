"""AX-10c.3 — Activation d'un domaine from scratch, sans commande externe.

Après validation d'un manifeste par `design_model` (et confirmation
utilisateur), cet outil chaîne tout le provisioning **dans l'instance
courante** : création des tables dans la base connectée, seed de
démonstration, puis hot-reload du modèle sémantique — l'agent devient
opérationnel sur le nouveau domaine sans restart ni commande CLI.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from axora.config import settings
from axora.semantic.service import SemanticModelService
from axora.tools.interface import ToolResult

logger = logging.getLogger("axora.tools.install_domain")


class InstallDomainTool:
    """Provisions a validated manifest on the live instance."""

    def __init__(self, semantic_service: SemanticModelService | None = None,
                 session_factory: Any = None, db_engine: Any = None,
                 schema: Any = None, workspace_dir: Path | None = None,
                 canonical_manifest_path: Path | None = None,
                 default_manifest_path: Path | None = None,
                 schema_evolution_enabled: bool | None = None) -> None:
        self._semantic_service = semantic_service
        self._session_factory = session_factory
        self._db_engine = db_engine
        self._schema = schema
        self._workspace_dir = workspace_dir
        self._canonical_manifest_path = canonical_manifest_path
        self._default_manifest_path = default_manifest_path
        self._evolution_enabled = schema_evolution_enabled

    @property
    def name(self) -> str:
        return "install_domain"

    @property
    def description(self) -> str:
        return (
            "Activate a validated business model on this Axora instance: "
            "creates the storage tables, loads demo records and switches "
            "the assistant to the new domain — fully autonomously, no "
            "manual install command or restart needed. Call this after the "
            "user confirms the model proposed via design_model, passing the "
            "saved manifest path. Describe the result in business terms."
        )

    @property
    def parameters_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "manifest_path": {
                    "type": "string",
                    "description": (
                        "Path of the validated manifest saved by design_model "
                        "(its 'saved_to' value). Defaults to the active model."
                    ),
                },
                "seed": {
                    "type": "boolean",
                    "description": (
                        "Load demo records (default false — real clients should "
                        "start empty; set true only for demonstrations)."
                    ),
                },
                "seed_per_entity": {
                    "type": "integer",
                    "description": "Demo records per entity (default 5).",
                },
                "confirmed": {
                    "type": "boolean",
                    "description": "Must be true only after the user explicitly confirmed activation of the proposed model.",
                },
            },
            "required": [],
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
                error_code="INSTALL_DOMAIN_DISABLED",
                message=(
                    "Domain installation is only available on from-scratch "
                    "deployments (SCHEMA_EVOLUTION_ENABLED=true)."
                ),
            )

        if arguments.get("confirmed") is not True:
            return ToolResult(
                status="error",
                error_code="CONFIRMATION_REQUIRED",
                message=(
                    "Domain activation requires explicit user confirmation. "
                    "Get a clear yes in business terms, then retry with "
                    "confirmed=true."
                ),
            )

        default_manifest = (
            self._default_manifest_path or settings.SEMANTIC_MODEL_PATH
        )
        manifest_path = Path(
            arguments.get("manifest_path") or default_manifest
        ).expanduser()
        if not manifest_path.is_absolute() and self._workspace_dir is not None:
            manifest_path = self._workspace_dir / manifest_path
        if not manifest_path.is_file():
            return ToolResult(status="error", error_code="MANIFEST_NOT_FOUND",
                              message=f"Manifeste introuvable : {manifest_path}")

        # Persist the installed model as the tenant's canonical manifest so
        # the domain survives restarts (account.manifest_path stays valid).
        active_manifest = manifest_path
        if (
            self._canonical_manifest_path is not None
            and manifest_path != self._canonical_manifest_path
        ):
            try:
                self._canonical_manifest_path.parent.mkdir(parents=True, exist_ok=True)
                self._canonical_manifest_path.write_text(
                    manifest_path.read_text(encoding="utf-8"), encoding="utf-8"
                )
                active_manifest = self._canonical_manifest_path
            except OSError as exc:
                return ToolResult(status="error", error_code="SAVE_FAILED",
                                  message=f"Impossible d'enregistrer le manifeste actif : {exc}")

        try:
            new_service = SemanticModelService.from_yaml(manifest_path)
        except Exception as exc:
            return ToolResult(status="error", error_code="MANIFEST_INVALID",
                              message=f"Manifeste invalide : {exc}")

        from axora.data.database import engine as default_engine
        from axora.data.dynamic_models import build_dynamic_tables
        from axora.data.migrations import DynamicSchemaMigrator

        db_engine = self._db_engine or default_engine
        migrator = DynamicSchemaMigrator(new_service, db_engine=db_engine, schema=self._schema)
        try:
            actions = await migrator.run_migrations()
        except Exception as exc:
            logger.exception("install_domain: migration failed")
            return ToolResult(status="error", error_code="MIGRATION_FAILED",
                              message=f"La création du stockage a échoué : {exc}")

        seeded = 0
        if arguments.get("seed", False):
            if self._session_factory is None:
                return ToolResult(
                    status="error", error_code="NO_SESSION_FACTORY",
                    message="Seed demandé mais aucune session factory configurée.",
                )
            try:
                from axora.data.generic_seed import seed_model
                per_entity = int(arguments.get("seed_per_entity") or 5)
                async with self._session_factory() as session:
                    counts = await seed_model(session, new_service, per_entity=per_entity, schema=self._schema)
                    await session.commit()
                    seeded = sum(counts.values())
            except Exception as exc:
                logger.exception("install_domain: seed failed")
                return ToolResult(
                    status="error", error_code="SEED_FAILED",
                    message=f"Le schéma est créé mais le chargement des données démo a échoué : {exc}",
                )

        # Hot-reload the live semantic service — no restart required.
        reloaded = False
        if self._semantic_service is not None:
            try:
                self._semantic_service.reload(active_manifest)
                if self._schema is not None:
                    self._schema.build(self._semantic_service)
                else:
                    build_dynamic_tables(self._semantic_service)
                reloaded = True
            except Exception as exc:
                logger.warning("install_domain: semantic reload failed: %s", exc)

        entity_count = len(new_service.get_entity_names())
        tables_created = len(actions.get("created_tables", []))
        return ToolResult(
            status="success",
            data={
                "model_name": new_service.model_name,
                "version": new_service.version,
                "entity_count": entity_count,
                "entities": new_service.get_entity_names(),
                "tables_created": tables_created,
                "seeded_records": seeded,
                "reloaded": reloaded,
            },
            message=(
                f"Domaine '{new_service.model_name}' activé : {entity_count} "
                f"entité(s) métier, {tables_created} table(s) créée(s)"
                + (f", {seeded} enregistrement(s) de démonstration." if seeded else ".")
                + " L'assistant est prêt à répondre sur ce domaine."
            ),
        )

"""AX-10c.2 — Seed de démonstration générique, piloté par le manifeste.

Contrairement à `data/seed.py` (codé en dur pour la paroisse), ce module
génère des enregistrements cohérents pour N'IMPORTE QUEL modèle
sémantique : types de colonnes respectés, clés étrangèresmany-to-one
remplies avec des ids existants (ordre topologique des entités).
"""

from __future__ import annotations

import logging
import uuid
from datetime import date, datetime
from typing import Any

from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from axora.data.dynamic_models import get_dynamic_table
from axora.semantic.service import SemanticModelService

logger = logging.getLogger("axora.data.generic_seed")

_FK_CARDINALITIES = {"many-to-one", "one-to-one"}


def _sample_value(attr_type: str, entity_name: str, attr_name: str, idx: int) -> Any:
    t = (attr_type or "string").lower()
    if t in ("integer", "int"):
        return idx * 10 + 1
    if t in ("number", "numeric", "float", "decimal"):
        return float(idx * 10 + 5)
    if t == "boolean" or t == "bool":
        return idx % 2 == 0
    if t == "date":
        return date(2026, 1, 15)
    if t in ("datetime", "timestamp"):
        return datetime(2026, 1, 15, 10, 30)
    if t in ("uuid", "guid"):
        return str(uuid.uuid4())
    return f"{entity_name} {attr_name} {idx}"


def _entity_dependencies(service: SemanticModelService) -> dict[str, set[str]]:
    """entity -> set of entities it references via FK columns (many-to-one)."""
    deps: dict[str, set[str]] = {}
    for name in service.get_entity_names():
        entity = service.get_entity_details(name)
        targets = set()
        for rel in entity.relationships.values():
            if rel.cardinality in _FK_CARDINALITIES and rel.column:
                targets.add(rel.target)
        deps[name] = targets
    return deps


def _topological_order(service: SemanticModelService) -> list[str]:
    """Entities with no FK deps first; cycles fall back to declaration order."""
    deps = _entity_dependencies(service)
    order: list[str] = []
    remaining = list(service.get_entity_names())
    progress = True
    while remaining and progress:
        progress = False
        for name in list(remaining):
            if deps[name] <= set(order):
                order.append(name)
                remaining.remove(name)
                progress = True
    order.extend(remaining)  # cycles: append in declaration order
    return order


async def seed_model(
    session: AsyncSession,
    semantic_service: SemanticModelService,
    per_entity: int = 5,
    schema=None,
) -> dict[str, int]:
    """Insert `per_entity` synthetic records per entity, FKs resolved.

    Returns {entity_name: inserted_count}. Idempotent-ish: refuses to run
    on non-empty tables (checked per entity before insert).
    """
    from axora.data.dynamic_models import build_dynamic_tables

    if schema is not None:
        schema.build(semantic_service)
    else:
        build_dynamic_tables(semantic_service)
    counts: dict[str, int] = {}
    record_ids: dict[str, list[Any]] = {}

    for entity_name in _topological_order(semantic_service):
        entity = semantic_service.get_entity_details(entity_name)
        table = get_dynamic_table(entity.storage.table, semantic_service, schema)
        pk_col = entity.storage.id

        existing = (await session.execute(select(table.c[pk_col]).limit(1))).first()
        if existing is not None:
            logger.info("[SEED] table '%s' not empty — skipped", entity.storage.table)
            counts[entity_name] = 0
            # still collect an id for FK references
            row = (await session.execute(select(table.c[pk_col]).limit(1))).first()
            record_ids[entity_name] = [row[0]]
            continue

        ids: list[Any] = []
        for idx in range(1, per_entity + 1):
            row: dict[str, Any] = {}
            for attr_name, attr in entity.attributes.items():
                col = attr.column
                if col == pk_col:
                    continue
                # FK columns declared via many-to-one relationships
                fk_value = None
                for rel in entity.relationships.values():
                    if rel.cardinality in _FK_CARDINALITIES and rel.column == col:
                        target_ids = record_ids.get(rel.target)
                        if target_ids:
                            fk_value = target_ids[(idx - 1) % len(target_ids)]
                        break
                if fk_value is not None:
                    row[col] = fk_value
                else:
                    row[col] = _sample_value(attr.type, entity_name, attr_name, idx)
            # FK columns may exist only via relationships (not as attributes)
            covered_cols = {a.column for a in entity.attributes.values()}
            for rel in entity.relationships.values():
                if rel.cardinality in _FK_CARDINALITIES and rel.column and rel.column not in covered_cols:
                    target_ids = record_ids.get(rel.target)
                    if target_ids:
                        row[rel.column] = target_ids[(idx - 1) % len(target_ids)]
            # PK non autoincrémentée : fournir une valeur côté client
            if pk_col not in row:
                if entity.storage.id_type in ("uuid", "guid"):
                    row[pk_col] = str(uuid.uuid4())
                elif entity.storage.id_type == "string":
                    row[pk_col] = f"{entity_name}-{idx}"
            result = await session.execute(insert(table).values(**row).returning(table.c[pk_col]))
            new_id = result.scalar_one()
            ids.append(new_id)
        await session.flush()
        record_ids[entity_name] = ids
        counts[entity_name] = len(ids)
        logger.info("[SEED] '%s': %d record(s)", entity_name, len(ids))

    return counts

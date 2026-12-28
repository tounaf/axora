import logging
from typing import Any
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from axora.data.dynamic_models import get_dynamic_table
from axora.semantic.models import EntityDefinition
from axora.semantic.service import SemanticModelService

logger = logging.getLogger("axora.data.query_engine")


class QueryEngine:
    """Translates structured semantic queries into safe, parameterized SQLAlchemy async queries dynamically from the semantic model without static ORM classes."""

    def __init__(self, semantic_service: SemanticModelService) -> None:
        self._semantic_service = semantic_service

    async def execute_query(
        self,
        session: AsyncSession,
        entity_name: str,
        select_fields: list[str] | None = None,
        filters: list[dict[str, Any]] | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        entity_def = self._semantic_service.get_entity_details(entity_name)
        if not entity_def:
            logger.error(f"[QUERY ENGINE] Unknown entity name: '{entity_name}'")
            raise ValueError(f"Unknown target entity or synonym: '{entity_name}'")

        table_name = entity_def.storage.table
        primary_table = get_dynamic_table(table_name, self._semantic_service)

        stmt = select(primary_table)
        joined_tables = set()
        filters = filters or []

        logger.info(f"[QUERY ENGINE] Building SQL select for entity '{entity_name}' (table '{table_name}') with {len(filters)} filters.")

        for flt in filters:
            if isinstance(flt, (list, tuple)):
                if len(flt) >= 3:
                    path, operator, value = flt[0], flt[1], flt[2]
                elif len(flt) == 2:
                    path, operator, value = flt[0], "equals", flt[1]
                else:
                    continue
            else:
                path = flt.get("path")
                operator = flt.get("operator", "equals")
                value = flt.get("value")

            if not path:
                continue

            parts = path.split(".")
            if len(parts) == 1:
                attr_name = parts[0]
                attr_def = entity_def.attributes.get(attr_name)
                col_name = attr_def.column if attr_def else attr_name
                if col_name in primary_table.c:
                    column = primary_table.c[col_name]
                    stmt = self._apply_filter(stmt, column, operator, value)
                    logger.info(f"[QUERY ENGINE] Applied direct filter: {col_name} {operator} '{value}'")

            elif len(parts) == 2:
                rel_name, target_attr = parts[0], parts[1]
                rel_def = entity_def.relationships.get(rel_name)
                if rel_def is None:
                    rel_def = self._match_relationship_fuzzy(entity_def, rel_name)

                if rel_def:
                    target_entity_def = self._semantic_service.get_entity_details(rel_def.target)
                    if target_entity_def:
                        target_table_name = target_entity_def.storage.table
                        target_table = get_dynamic_table(target_table_name, self._semantic_service)

                        if rel_def.cardinality == "many-to-many" and rel_def.through:
                            through_table_name = rel_def.through
                            if through_table_name not in joined_tables:
                                through_table = get_dynamic_table(through_table_name, self._semantic_service)
                                target_entity_name = rel_def.target.lower()
                                primary_fk = next(
                                    (c for c in (f"{table_name}_id", f"{entity_name.lower()}_id") if c in through_table.c),
                                    None,
                                )
                                target_fk = next(
                                    (c for c in (f"{target_table_name}_id", f"{target_entity_name}_id") if c in through_table.c),
                                    None,
                                )
                                if primary_fk and target_fk and entity_def.storage.id in primary_table.c:
                                    stmt = stmt.join(
                                        through_table,
                                        primary_table.c[entity_def.storage.id] == through_table.c[primary_fk],
                                    ).join(
                                        target_table,
                                        target_table.c[target_entity_def.storage.id] == through_table.c[target_fk],
                                    )
                                    joined_tables.add(through_table_name)
                                    joined_tables.add(target_table_name)
                                    logger.info(
                                        f"[QUERY ENGINE] Joined '{target_table_name}' via junction '{through_table_name}' "
                                        f"for relationship '{rel_name}'"
                                    )
                        elif target_table_name not in joined_tables and target_table_name != table_name:
                            join_pair = self._resolve_join_columns(
                                entity_def=entity_def,
                                rel_def=rel_def,
                                rel_name=rel_name,
                                primary_table=primary_table,
                                target_table=target_table,
                                target_entity_def=target_entity_def,
                                table_name=table_name,
                                target_table_name=target_table_name,
                            )
                            if join_pair is not None:
                                left_col, right_col = join_pair
                                stmt = stmt.join(target_table, left_col == right_col)
                            else:
                                stmt = stmt.join(target_table)

                            joined_tables.add(target_table_name)
                            logger.info(f"[QUERY ENGINE] Joined table '{target_table_name}' via relationship '{rel_name}'")

                        target_attr_def = target_entity_def.attributes.get(target_attr)
                        col_name = target_attr_def.column if target_attr_def else target_attr
                        if col_name in target_table.c:
                            column = target_table.c[col_name]
                            stmt = self._apply_filter(stmt, column, operator, value)
                            logger.info(f"[QUERY ENGINE] Applied relational filter: {target_table_name}.{col_name} {operator} '{value}'")

        stmt = stmt.limit(min(limit, 200))
        result = await session.execute(stmt)
        rows = result.fetchall()

        output = []
        for row in rows:
            row_mapping = dict(row._mapping)
            full_record = {}

            # Populate direct entity attributes
            for attr_key, attr_def in entity_def.attributes.items():
                col_name = attr_def.column
                if col_name in row_mapping:
                    val = row_mapping[col_name]
                    full_record[attr_key] = str(val) if not isinstance(val, (int, float, bool, type(None))) else val

            # Dynamically enrich record with relationship properties
            await self._enrich_record_with_relationships(session, entity_def, full_record, row_mapping)

            # Apply select_fields projection if specified
            if select_fields:
                projected_record = {}
                for field in select_fields:
                    if field in full_record:
                        projected_record[field] = full_record[field]
                    else:
                        attr_def = entity_def.attributes.get(field)
                        col_name = attr_def.column if attr_def else field
                        if col_name in row_mapping:
                            val = row_mapping[col_name]
                            projected_record[field] = str(val) if not isinstance(val, (int, float, bool, type(None))) else val
                output.append(projected_record)
            else:
                output.append(full_record)

        logger.info(f"[QUERY ENGINE SUCCESS] Returning {len(output)} mapped records.")
        return output

    async def _enrich_record_with_relationships(
        self,
        session: AsyncSession,
        entity_def: EntityDefinition,
        record: dict[str, Any],
        raw_row_mapping: dict[str, Any],
    ) -> None:
        """Dynamically resolves and attaches relationship fields to an entity record dictionary."""
        raw_record_id = raw_row_mapping.get(entity_def.storage.id)
        if raw_record_id is None:
            return

        str_record_id = str(raw_record_id)

        for rel_name, rel_def in entity_def.relationships.items():
            target_entity_def = self._semantic_service.get_entity_details(rel_def.target)
            if not target_entity_def:
                continue

            target_table_name = target_entity_def.storage.table
            target_table = get_dynamic_table(target_table_name, self._semantic_service)
            target_entity_name = rel_def.target.lower()

            # 1. Many-To-One Relationship (e.g. Membre -> Paroisse via paroisse_id, Membre -> Zone via zone_geographique_id)
            if rel_def.cardinality in ("many-to-one", "one-to-one"):
                fk_candidates = []
                if rel_def.column:
                    fk_candidates.append(rel_def.column)
                fk_candidates += [
                    f"{target_table_name}_id",
                    f"{rel_name}_id",
                    f"{target_entity_name}_id",
                ]
                fk_col = None
                for candidate in fk_candidates:
                    if candidate in raw_row_mapping and raw_row_mapping[candidate] is not None:
                        fk_col = candidate
                        break

                if fk_col and raw_row_mapping[fk_col] is not None:
                    fk_val = str(raw_row_mapping[fk_col])
                    target_id_col = target_table.c[target_entity_def.storage.id]
                    stmt = select(target_table).where(
                        target_id_col == self._coerce_filter_value(target_id_col, fk_val)
                    )
                    res = await session.execute(stmt)
                    rel_row = res.fetchone()
                    if rel_row:
                        m = rel_row._mapping
                        display_val = m.get("nom") or m.get("code") or m.get("name") or fk_val
                        record[rel_name] = display_val
                        record[f"{rel_name}.nom"] = display_val
                    else:
                        record[rel_name] = None
                        record[f"{rel_name}.nom"] = None
                else:
                    record[rel_name] = None
                    record[f"{rel_name}.nom"] = None

            # 2. Many-To-Many Relationship (e.g. Membre <-> Association via adhesion_association)
            elif rel_def.cardinality == "many-to-many" and rel_def.through:
                through_table_name = rel_def.through
                through_table = get_dynamic_table(through_table_name, self._semantic_service)

                primary_fk_candidates = [f"{entity_def.storage.table}_id"]
                target_fk_candidates = [f"{target_table_name}_id", f"{target_entity_name}_id"]

                primary_fk = next((c for c in primary_fk_candidates if c in through_table.c), None)
                target_fk = next((c for c in target_fk_candidates if c in through_table.c), None)

                if primary_fk and target_fk:
                    stmt = (
                        select(target_table)
                        .join(through_table, target_table.c[target_entity_def.storage.id] == through_table.c[target_fk])
                        .where(
                            through_table.c[primary_fk]
                            == self._coerce_filter_value(through_table.c[primary_fk], str_record_id)
                        )
                    )
                    res = await session.execute(stmt)
                    rel_rows = res.fetchall()
                    names = []
                    for r in rel_rows:
                        m = r._mapping
                        val = m.get("nom") or m.get("code") or m.get("name")
                        if val:
                            names.append(str(val))
                    record[rel_name] = names
                    record[f"{rel_name}.nom"] = ", ".join(names) if names else None

            # 3. One-To-Many Relationship (e.g. Paroisse -> Membres or Association -> Membres)
            elif rel_def.cardinality == "one-to-many":
                primary_fk = self._find_back_fk_column(
                    target_entity_def=target_entity_def,
                    target_table=target_table,
                    table_name=entity_def.storage.table,
                )

                if primary_fk:
                    stmt = select(target_table).where(
                        target_table.c[primary_fk]
                        == self._coerce_filter_value(target_table.c[primary_fk], str_record_id)
                    )
                    res = await session.execute(stmt)
                    rel_rows = res.fetchall()
                    names = []
                    for r in rel_rows:
                        m = r._mapping
                        val = m.get("nom") or m.get("prenom") or m.get("code")
                        if val:
                            names.append(str(val))
                    record[rel_name] = names

    def _find_back_fk_column(
        self,
        *,
        target_entity_def: EntityDefinition,
        target_table,
        table_name: str,
    ) -> str | None:
        """Locate the column on the target (many) side that references this entity."""
        candidates = [f"{table_name}_id"]
        for back_name, back_rel in target_entity_def.relationships.items():
            if back_rel.cardinality not in ("many-to-one", "one-to-one"):
                continue
            back_target = self._semantic_service.get_entity_details(back_rel.target)
            if not back_target or back_target.storage.table != table_name:
                continue
            if back_rel.column:
                candidates.append(back_rel.column)
            candidates += [f"{back_name}_id"]
        return next((c for c in candidates if c in target_table.c), None)

    def _match_relationship_fuzzy(self, entity_def: EntityDefinition, rel_name: str):
        """Tolerate singular/plural or target-entity-name guesses for filter paths.

        LLMs often emit 'association.nom' when the declared relationship is
        'associations' (or name the target entity instead of the relation).
        """
        wanted = rel_name.lower().rstrip("s")
        for name, rdef in entity_def.relationships.items():
            if name.lower().rstrip("s") == wanted:
                return rdef
        for rdef in entity_def.relationships.values():
            target_name = rdef.target.lower()
            if target_name.rstrip("s") == wanted or target_name == rel_name.lower():
                return rdef
        return None

    def _resolve_join_columns(
        self,
        *,
        entity_def: EntityDefinition,
        rel_def,
        rel_name: str,
        primary_table,
        target_table,
        target_entity_def: EntityDefinition,
        table_name: str,
        target_table_name: str,
    ):
        """Find explicit (left_col, right_col) for a relationship join.

        Honors RelationshipDefinition.column, then conventional FK names on
        both sides (many-to-one FK on source, one-to-many FK on target).
        """
        target_id = target_entity_def.storage.id
        source_id = entity_def.storage.id

        if rel_def.cardinality in ("many-to-one", "one-to-one"):
            candidates = []
            if rel_def.column:
                candidates.append(rel_def.column)
            candidates += [
                f"{target_table_name}_id",
                f"{rel_name}_id",
                f"{rel_def.target.lower()}_id",
            ]
            for col in candidates:
                if col in primary_table.c and target_id in target_table.c:
                    return primary_table.c[col], target_table.c[target_id]

        elif rel_def.cardinality == "one-to-many":
            # The FK lives on the target table and points back to this entity.
            back_col = self._find_back_fk_column(
                target_entity_def=target_entity_def,
                target_table=target_table,
                table_name=table_name,
            )
            if back_col and source_id in primary_table.c:
                return primary_table.c[source_id], target_table.c[back_col]
        return None

    @staticmethod
    def _coerce_filter_value(column, value: Any) -> Any:
        """Coerce string filter values to the column's SQL type.

        LLMs emit filter values as JSON strings; strict engines like
        PostgreSQL reject `bigint = '1'` or `timestamp = '2026-01-01'`.
        """
        if value is None or not isinstance(value, str):
            return value
        try:
            import sqlalchemy as sa
            from decimal import Decimal, InvalidOperation
            from datetime import date, datetime

            col_type = getattr(column, "type", None)
            if isinstance(col_type, (sa.Integer, sa.BigInteger, sa.SmallInteger)):
                return int(value)
            if isinstance(col_type, sa.Numeric):
                return Decimal(value)
            if isinstance(col_type, sa.Boolean):
                return value.strip().lower() in ("true", "1", "yes", "oui")
            if isinstance(col_type, (sa.DateTime,)):
                for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
                    try:
                        return datetime.strptime(value.strip(), fmt)
                    except ValueError:
                        continue
            elif isinstance(col_type, sa.Date):
                for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y"):
                    try:
                        return date.strptime(value.strip(), fmt)
                    except ValueError:
                        continue
        except (ValueError, InvalidOperation, TypeError):
            pass
        return value

    def _apply_filter(self, stmt, column, operator: str, value: Any):
        value = self._coerce_filter_value(column, value)
        if operator == "equals":
            return stmt.where(column == value)
        elif operator == "contains":
            import sqlalchemy as sa
            target = column if isinstance(getattr(column, "type", None), sa.String) else sa.cast(column, sa.String)
            return stmt.where(target.ilike(f"%{value}%"))
        elif operator == "greater_than":
            return stmt.where(column > value)
        elif operator == "less_than":
            return stmt.where(column < value)
        return stmt

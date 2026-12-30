import logging
from decimal import Decimal
from typing import Any
from sqlalchemy import distinct, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from axora.data.dynamic_models import DynamicSchema, get_dynamic_table
from axora.semantic.models import EntityDefinition
from axora.semantic.service import SemanticModelService

logger = logging.getLogger("axora.data.query_engine")


def _serialize_value(value: Any) -> Any:
    """JSON-safe scalar: Decimal → float (sinon '21280446031.86' string),
    primitives conservés, le reste en str."""
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (int, float, bool, type(None))):
        return value
    return str(value)


class QueryEngine:
    """Translates structured semantic queries into safe, parameterized SQLAlchemy async queries dynamically from the semantic model without static ORM classes."""

    def __init__(self, semantic_service: SemanticModelService, schema: DynamicSchema | None = None) -> None:
        self._semantic_service = semantic_service
        self._schema = schema

    async def execute_query(
        self,
        session: AsyncSession,
        entity_name: str,
        select_fields: list[str] | None = None,
        filters: list[dict[str, Any]] | None = None,
        limit: int = 50,
        group_by: list[str] | None = None,
        measures: list[dict[str, Any]] | None = None,
        sort: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        entity_def = self._semantic_service.get_entity_details(entity_name)
        if not entity_def:
            logger.error(f"[QUERY ENGINE] Unknown entity name: '{entity_name}'")
            raise ValueError(f"Unknown target entity or synonym: '{entity_name}'")

        table_name = entity_def.storage.table
        primary_table = get_dynamic_table(table_name, self._semantic_service, self._schema)

        stmt = select(primary_table)
        joined_tables: set = set()
        filters = filters or []

        logger.info(f"[QUERY ENGINE] Building SQL select for entity '{entity_name}' (table '{table_name}') with {len(filters)} filters.")

        stmt, joined_tables = self._apply_filters(
            stmt=stmt, joined_tables=joined_tables, entity_name=entity_name,
            entity_def=entity_def, primary_table=primary_table,
            table_name=table_name, filters=filters,
        )

        if group_by or measures:
            return await self._execute_aggregation(
                session=session,
                entity_name=entity_name,
                entity_def=entity_def,
                primary_table=primary_table,
                table_name=table_name,
                stmt=stmt,
                joined_tables=joined_tables,
                group_by=group_by or [],
                measures=measures or [],
                sort=sort,
                limit=limit,
            )

        # Tri sur requête simple (paths relationnels supportés)
        stmt, _sorted = self._apply_sort(stmt, joined_tables, entity_name, entity_def,
                                         primary_table, table_name, sort)

        stmt = stmt.limit(min(limit, 200))
        result = await session.execute(stmt)
        rows = result.fetchall()

        output = await self._serialize_rows(session, rows, entity_def, select_fields)
        await self._inject_photo_urls(session, output, entity_def)

        logger.info(f"[QUERY ENGINE SUCCESS] Returning {len(output)} mapped records.")
        return output

    def _apply_filters(
        self, *, stmt, joined_tables: set, entity_name: str, entity_def: EntityDefinition,
        primary_table, table_name: str, filters: list,
    ):
        """Apply semantic filter list to the statement (shared by execute_query/query_page)."""
        for flt in filters or []:
            if isinstance(flt, (list, tuple)):
                if len(flt) >= 3:
                    path, operator, value = flt[0], flt[1], flt[2]
                elif len(flt) == 2:
                    path, operator, value = flt[0], "equals", flt[1]
                else:
                    continue
            elif isinstance(flt, dict):
                path = flt.get("path")
                operator = flt.get("operator", "equals")
                value = flt.get("value")
            else:
                logger.warning(f"[QUERY ENGINE] Ignoring malformed filter: {flt!r}")
                continue

            if not path:
                continue

            stmt, column = self._resolve_column(
                stmt=stmt,
                joined_tables=joined_tables,
                entity_name=entity_name,
                entity_def=entity_def,
                primary_table=primary_table,
                table_name=table_name,
                path=path,
            )
            if column is not None:
                stmt = self._apply_filter(stmt, column, operator, value)
                logger.info(f"[QUERY ENGINE] Applied filter: {path} {operator} '{value}'")
        return stmt, joined_tables

    def _apply_sort(
        self, stmt, joined_tables: set, entity_name: str, entity_def: EntityDefinition,
        primary_table, table_name: str, sort: dict[str, Any] | None,
    ):
        """ORDER BY for plain (non-aggregate) queries — supports 'rel.attr' paths.

        Returns (stmt, applied).
        """
        if not sort or not sort.get("field"):
            return stmt, False
        stmt, column = self._resolve_column(
            stmt=stmt, joined_tables=joined_tables, entity_name=entity_name,
            entity_def=entity_def, primary_table=primary_table,
            table_name=table_name, path=sort["field"],
        )
        if column is None:
            return stmt, False
        direction = str(sort.get("direction") or "asc").lower()
        stmt = stmt.order_by(column.desc() if direction == "desc" else column.asc())
        # Tie-breaker PK pour une pagination stable
        pk_col = entity_def.storage.id
        if pk_col in primary_table.c:
            stmt = stmt.order_by(primary_table.c[pk_col])
        return stmt, True

    async def _serialize_rows(
        self, session: AsyncSession, rows: list, entity_def: EntityDefinition,
        select_fields: list[str] | None, enrich: bool = True,
    ) -> list[dict[str, Any]]:
        """Map raw SQL rows to semantic attribute dicts (+ PK + relations)."""
        pk_col = entity_def.storage.id
        output = []
        for row in rows:
            row_mapping = dict(row._mapping)
            full_record = {}

            for attr_key, attr_def in entity_def.attributes.items():
                col_name = attr_def.column
                if col_name in row_mapping:
                    val = row_mapping[col_name]
                    full_record[attr_key] = _serialize_value(val)

            if pk_col in row_mapping:
                full_record[pk_col] = _serialize_value(row_mapping[pk_col])

            if enrich:
                await self._enrich_record_with_relationships(session, entity_def, full_record, row_mapping)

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
                            projected_record[field] = _serialize_value(val)
                if pk_col in full_record:
                    projected_record[pk_col] = full_record[pk_col]
                output.append(projected_record)
            else:
                output.append(full_record)
        return output

    async def _inject_photo_urls(
        self, session: AsyncSession, records: list[dict[str, Any]],
        entity_def: EntityDefinition,
    ) -> None:
        """Convention photo de profil : la première image/* liée à
        l'enregistrement (axora_files.entity/record_id) devient
        `_photo_url` — affichée en vignette par les vues. Une seule
        requête groupée pour toute la page ; silencieux si axora_files
        n'existe pas (legacy sans module fichiers)."""
        if not records:
            return
        pk_key = entity_def.storage.id
        pks = [str(r.get(pk_key)) for r in records if r.get(pk_key) is not None]
        if not pks:
            return
        try:
            from axora.files.models import axora_files_table
            stmt = (
                select(axora_files_table.c.record_id, axora_files_table.c.id)
                .where(
                    axora_files_table.c.record_id.in_(pks),
                    axora_files_table.c.mime.like("image/%"),
                )
                .order_by(axora_files_table.c.created_at)
            )
            file_rows = (await session.execute(stmt)).all()
        except Exception:
            return
        photo: dict[str, str] = {}
        for record_id, file_id in file_rows:
            photo.setdefault(str(record_id), str(file_id))
        for rec in records:
            fid = photo.get(str(rec.get(pk_key)))
            if fid:
                rec["_photo_url"] = f"/api/v1/files/{fid}/download?inline=1"

    async def query_page(
        self,
        session: AsyncSession,
        entity_name: str,
        select_fields: list[str] | None = None,
        filters: list[dict[str, Any]] | None = None,
        sort: dict[str, Any] | None = None,
        limit: int = 50,
        offset: int = 0,
        enrich: bool = True,
    ) -> dict[str, Any]:
        """Server-side pagination : {rows, total} avec filtres + tri.

        Partage exactement le même chemin de filtres que execute_query —
        les vues interactives paginent donc sur le même sous-ensemble
        que celui affiché initialement.
        """
        entity_def = self._semantic_service.get_entity_details(entity_name)
        if not entity_def:
            raise ValueError(f"Unknown target entity or synonym: '{entity_name}'")

        table_name = entity_def.storage.table
        primary_table = get_dynamic_table(table_name, self._semantic_service, self._schema)
        pk_col = entity_def.storage.id

        stmt = select(primary_table)
        stmt, joined_tables = self._apply_filters(
            stmt=stmt, joined_tables=set(), entity_name=entity_name,
            entity_def=entity_def, primary_table=primary_table,
            table_name=table_name, filters=filters or [],
        )
        stmt, sorted_ok = self._apply_sort(stmt, joined_tables, entity_name, entity_def,
                                           primary_table, table_name, sort)
        if not sorted_ok and pk_col in primary_table.c:
            stmt = stmt.order_by(primary_table.c[pk_col])

        # COUNT DISTINCT pk — les jointures one-to-many dupliqueraient sinon
        count_stmt = (
            stmt.order_by(None)
            .with_only_columns(func.count(distinct(primary_table.c[pk_col])))
        )
        total = (await session.execute(count_stmt)).scalar() or 0

        stmt = stmt.limit(max(1, min(int(limit), 5000))).offset(max(0, int(offset)))
        rows = (await session.execute(stmt)).fetchall()
        output = await self._serialize_rows(session, rows, entity_def, select_fields, enrich=enrich)
        await self._inject_photo_urls(session, output, entity_def)
        return {"rows": output, "total": int(total)}

    def _resolve_column(
        self,
        *,
        stmt,
        joined_tables: set,
        entity_name: str,
        entity_def: EntityDefinition,
        primary_table,
        table_name: str,
        path: str,
    ):
        """Resolve an 'attr' or 'relationship.attr' path to a SQL column.

        Returns (stmt, column); stmt may gain joins for relational paths and
        column is None when the path cannot be resolved.
        """
        parts = path.split(".")
        if len(parts) == 1:
            attr_name = parts[0]
            attr_def = entity_def.attributes.get(attr_name)
            col_name = attr_def.column if attr_def else attr_name
            if col_name in primary_table.c:
                return stmt, primary_table.c[col_name]
            return stmt, None

        if len(parts) != 2:
            return stmt, None

        rel_name, target_attr = parts
        rel_def = entity_def.relationships.get(rel_name)
        if rel_def is None:
            rel_def = self._match_relationship_fuzzy(entity_def, rel_name)
        if not rel_def:
            return stmt, None

        target_entity_def = self._semantic_service.get_entity_details(rel_def.target)
        if not target_entity_def:
            return stmt, None

        target_table_name = target_entity_def.storage.table
        target_table = get_dynamic_table(target_table_name, self._semantic_service, self._schema)

        if rel_def.cardinality == "many-to-many" and rel_def.through:
            through_table_name = rel_def.through
            if through_table_name not in joined_tables:
                through_table = get_dynamic_table(through_table_name, self._semantic_service, self._schema)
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
            return stmt, target_table.c[col_name]
        return stmt, None

    async def _execute_aggregation(
        self,
        *,
        session: AsyncSession,
        entity_name: str,
        entity_def: EntityDefinition,
        primary_table,
        table_name: str,
        stmt,
        joined_tables: set,
        group_by: list[str],
        measures: list[dict[str, Any]],
        sort: dict[str, Any] | None,
        limit: int,
    ) -> list[dict[str, Any]]:
        """Run a GROUP BY aggregation query (counts, sums, rankings, etc.)."""
        import sqlalchemy as sa

        group_exprs: list[tuple[Any, Any]] = []
        measure_exprs: list[Any] = []
        expr_by_label: dict[str, Any] = {}

        for path in group_by:
            grain = None
            base_path = path
            if ":" in path:
                head, _, suffix = path.rpartition(":")
                if suffix in ("year", "quarter", "month", "week", "day"):
                    base_path, grain = head, suffix
            stmt, column = self._resolve_column(
                stmt=stmt,
                joined_tables=joined_tables,
                entity_name=entity_name,
                entity_def=entity_def,
                primary_table=primary_table,
                table_name=table_name,
                path=base_path,
            )
            if column is None:
                logger.warning(f"[QUERY ENGINE] aggregate group_by path unresolved: {path}")
                continue
            if grain:
                column = self._date_trunc(column, grain, self._dialect_name(session))
            label = f"{base_path}_{grain}" if grain else base_path
            expr = column.label(label)
            group_exprs.append((column, expr))
            expr_by_label[label] = expr
            expr_by_label[path] = expr

        measure_functions = {
            "sum": sa.func.sum,
            "count": sa.func.count,
            "avg": sa.func.avg,
            "min": sa.func.min,
            "max": sa.func.max,
        }
        for measure in measures:
            if not isinstance(measure, dict):
                continue
            fn_name = str(measure.get("function") or "count").lower()
            field = measure.get("field")
            factory = measure_functions.get(fn_name)
            if factory is None:
                logger.warning(f"[QUERY ENGINE] unknown aggregate function: {fn_name}")
                continue
            if fn_name == "count" and not field:
                label = "count"
                # count(*) sans colonne référencée perd le FROM (SQLAlchemy
                # déduit les tables des colonnes sélectionnées) → compter la
                # PK de la table primaire à la place.
                pk_col = primary_table.c.get(entity_def.storage.id)
                if pk_col is None:
                    pk_col = next(iter(primary_table.c))
                expr = sa.func.count(pk_col).label(label)
            else:
                if not field:
                    continue
                stmt, column = self._resolve_column(
                    stmt=stmt,
                    joined_tables=joined_tables,
                    entity_name=entity_name,
                    entity_def=entity_def,
                    primary_table=primary_table,
                    table_name=table_name,
                    path=field,
                )
                if column is None:
                    logger.warning(f"[QUERY ENGINE] aggregate measure field unresolved: {field}")
                    continue
                label = f"{fn_name}_{field}"
                expr = factory(column).label(label)
            measure_exprs.append(expr)
            expr_by_label[label] = expr

        select_exprs = [expr for _, expr in group_exprs] + measure_exprs
        if not select_exprs:
            return []

        stmt = stmt.with_only_columns(*select_exprs)
        if group_exprs:
            stmt = stmt.group_by(*[col for col, _ in group_exprs])

        if sort and isinstance(sort, dict):
            sort_field = sort.get("field")
            direction = str(sort.get("direction") or "desc").lower()
            order_expr = expr_by_label.get(sort_field)
            if order_expr is not None:
                stmt = stmt.order_by(order_expr.desc() if direction == "desc" else order_expr.asc())
            else:
                logger.warning(f"[QUERY ENGINE] aggregate sort field unknown: {sort_field}")

        stmt = stmt.limit(min(limit, 200))
        result = await session.execute(stmt)
        rows = result.fetchall()

        output = []
        for row in rows:
            output.append(
                {
                    k: _serialize_value(v)
                    for k, v in row._mapping.items()
                }
            )
        logger.info(f"[QUERY ENGINE SUCCESS] aggregate returned {len(output)} rows.")
        return output

    @staticmethod
    def _dialect_name(session: AsyncSession) -> str:
        try:
            sync_session = getattr(session, "sync_session", session)
            return sync_session.get_bind().dialect.name
        except Exception:
            return "postgresql"

    @staticmethod
    def _date_trunc(column: Any, grain: str, dialect_name: str) -> Any:
        import sqlalchemy as sa

        if dialect_name == "sqlite":
            if grain == "year":
                return sa.func.strftime("%Y", column)
            if grain == "quarter":
                month = sa.cast(sa.func.strftime("%m", column), sa.Integer)
                quarter = sa.cast((month + 2) / 3, sa.String)
                return sa.func.strftime("%Y", column) + "-Q" + quarter
            if grain == "month":
                return sa.func.strftime("%Y-%m", column)
            if grain == "week":
                return sa.func.strftime("%Y-W%W", column)
            return sa.func.strftime("%Y-%m-%d", column)
        # Postgres : to_char produit des libellés propres ('2026', '2026-03',
        # '2026-Q1') au lieu de timestamps '2026-03-01 00:00:00'.
        formats = {
            "year": "YYYY",
            "quarter": 'YYYY"-Q"Q',
            "month": "YYYY-MM",
            "week": 'IYYY"-W"IW',
            "day": "YYYY-MM-DD",
        }
        return sa.func.to_char(sa.func.date_trunc(grain, column), formats.get(grain, "YYYY-MM-DD"))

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
            target_table = get_dynamic_table(target_table_name, self._semantic_service, self._schema)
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
                        display_val = self._display_value(rel_row._mapping, target_entity_def) or fk_val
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
                through_table = get_dynamic_table(through_table_name, self._semantic_service, self._schema)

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
                        val = self._display_value(r._mapping, target_entity_def)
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
                        val = self._display_value(r._mapping, target_entity_def)
                        if val:
                            names.append(str(val))
                    record[rel_name] = names

    _DISPLAY_ATTR_PRIORITY = (
        "nom_complet", "full_name", "nom", "name", "title", "libelle",
        "code", "prenom", "label",
    )

    @classmethod
    def _display_value(cls, row_mapping: dict, entity_def: EntityDefinition | None):
        """Libellé d'affichage d'une ligne cible — attributs sémantiques
        d'abord (mappés vers leur colonne réelle), colonnes brutes ensuite."""
        if entity_def is not None:
            for wanted in cls._DISPLAY_ATTR_PRIORITY:
                attr = entity_def.attributes.get(wanted)
                if attr is not None:
                    val = row_mapping.get(attr.column)
                    if val:
                        return val
        for key in ("nom", "name", "code", "nom_complet", "full_name", "title", "libelle", "prenom"):
            val = row_mapping.get(key)
            if val:
                return val
        return None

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
            from datetime import datetime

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
                        return datetime.strptime(value.strip(), fmt).date()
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
        elif operator == "in":
            values = value if isinstance(value, list) else [value]
            coerced = [self._coerce_filter_value(column, v) for v in values]
            return stmt.where(column.in_(coerced))
        elif operator == "during":
            import sqlalchemy as sa
            bounds = self._during_bounds(column, value)
            if bounds is None:
                logger.warning(f"[QUERY ENGINE] Invalid 'during' value: {value!r}")
                return stmt.where(sa.false())
            start, end = bounds
            return stmt.where(column >= start, column < end)
        elif operator == "greater_than":
            return stmt.where(column > value)
        elif operator == "less_than":
            return stmt.where(column < value)
        return stmt

    @staticmethod
    def _during_bounds(column, value: Any):
        """Translate a 'during' period value into [start, end) bounds.

        Accepted formats: 'YYYY' (year), 'YYYY-MM' (month), 'YYYY-Qn'
        (quarter), 'YYYY-MM-DD' (single day). Bounds match the column type
        (date vs datetime) so strict engines like PostgreSQL accept them.
        """
        import re
        import sqlalchemy as sa
        from datetime import date, datetime, timedelta

        # _coerce_filter_value may already have converted the value to a
        # date/datetime for typed columns — treat it as a single-day range.
        if isinstance(value, (date, datetime)):
            return value, value + timedelta(days=1)
        if not isinstance(value, str):
            return None
        v = value.strip()
        col_type = getattr(column, "type", None)
        is_datetime = isinstance(col_type, (sa.DateTime,))

        def make(y: int, m: int, d: int = 1):
            return datetime(y, m, d) if is_datetime else date(y, m, d)

        def next_month(y: int, m: int):
            return (y + 1, 1) if m == 12 else (y, m + 1)

        match = re.fullmatch(r"(\d{4})-Q([1-4])", v, re.IGNORECASE)
        if match:
            y, q = int(match.group(1)), int(match.group(2))
            start_month = (q - 1) * 3 + 1
            end_y, end_m = next_month(y, start_month + 2)
            return make(y, start_month), make(end_y, end_m)

        match = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})", v)
        if match:
            y, m, d = int(match.group(1)), int(match.group(2)), int(match.group(3))
            try:
                start = make(y, m, d)
            except ValueError:
                return None
            return start, start + timedelta(days=1)

        match = re.fullmatch(r"(\d{4})-(\d{1,2})", v)
        if match:
            y, m = int(match.group(1)), int(match.group(2))
            if not 1 <= m <= 12:
                return None
            ey, em = next_month(y, m)
            return make(y, m), make(ey, em)

        match = re.fullmatch(r"\d{4}", v)
        if match:
            y = int(v)
            return make(y, 1), make(y + 1, 1)

        return None

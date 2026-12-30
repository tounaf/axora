import logging
from typing import Any
from axora.data.dynamic_models import DynamicSchema
from axora.data.query_engine import QueryEngine
from axora.semantic.service import SemanticModelService
from axora.tools.interface import ToolResult
from axora.tools.observation_store import ObservationStore, default_observation_store

logger = logging.getLogger("axora.tools.query_data")


class QueryDataTool:
    """Generic tool to safely query business data using abstract semantic filters."""

    def __init__(
        self,
        semantic_service: SemanticModelService,
        session_factory,
        observation_store: ObservationStore | None = None,
        schema: DynamicSchema | None = None,
    ) -> None:
        self._semantic_service = semantic_service
        self._session_factory = session_factory
        self._observation_store = observation_store or default_observation_store
        self._schema = schema
        self._query_engine = QueryEngine(semantic_service, schema)

    @property
    def name(self) -> str:
        return "query_data"

    @property
    def description(self) -> str:
        return (
            "Query business data through structured semantic filters. Supports entity selection, "
            "field projections, relational filters (e.g. 'manager.nom', 'client.ville'), aggregations "
            "(group_by/measures/sort for counts, totals, averages and rankings) and limits."
        )

    @property
    def parameters_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "entity": {
                    "type": "string",
                    "description": "Canonical entity or concept name to query (e.g. 'Employe', 'Client').",
                },
                "select": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "List of attributes/columns to retrieve.",
                },
                "filters": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string", "description": "Field or relational path (e.g. 'nom', 'manager.nom', 'client.ville')."},
                            "operator": {"type": "string", "enum": ["equals", "contains", "in", "during", "greater_than", "less_than"]},
                            "value": {"description": "Value to match against (list for 'in'; 'YYYY', 'YYYY-MM', 'YYYY-Qn' or 'YYYY-MM-DD' for 'during')."},
                        },
                        "required": ["path", "operator", "value"],
                    },
                    "description": "List of filter conditions to apply.",
                },
                "group_by": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Attribute or relational paths to group rows by (e.g. 'status', "
                        "'product.name', 'order.customer.city'). For time-based breakdowns "
                        "append a grain suffix to a date field: 'order_date:year', ':quarter', "
                        ":month', ':week' or ':day' — this returns one row per period in a "
                        "single query, never loop over periods manually. Use with measures "
                        "for counts, totals, averages and rankings."
                    ),
                },
                "measures": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "function": {"type": "string", "enum": ["sum", "count", "avg", "min", "max"]},
                            "field": {"type": "string", "description": "Attribute or relational path to aggregate (omit for count(*))."},
                        },
                        "required": ["function"],
                    },
                    "description": "Aggregations to compute per group (e.g. {'function': 'sum', 'field': 'quantity'}).",
                },
                "sort": {
                    "type": "object",
                    "properties": {
                        "field": {"type": "string", "description": "Group-by path or measure alias to sort on (e.g. 'sum_quantity', 'product.name')."},
                        "direction": {"type": "string", "enum": ["asc", "desc"]},
                    },
                    "description": "Ordering for aggregate results; only applies with group_by/measures.",
                },
                "limit": {
                    "type": "integer",
                    "description": "Maximum number of records to return (default: 50, max: 200).",
                    "default": 50,
                },
            },
            "required": ["entity"],
        }

    async def execute(self, arguments: dict[str, Any]) -> ToolResult:
        entity = arguments.get("entity")
        logger.info(f"[TOOL EXECUTING] query_data with arguments: {arguments}")

        if not entity:
            logger.error("[TOOL ERROR] query_data missing required 'entity' parameter.")
            return ToolResult(status="error", error_code="MISSING_ENTITY", message="The 'entity' parameter is required.")

        select_fields = arguments.get("select")
        filters = arguments.get("filters", [])
        limit = arguments.get("limit", 50)
        group_by = arguments.get("group_by")
        measures = arguments.get("measures")
        sort = arguments.get("sort")

        try:
            async with self._session_factory() as session:
                records = await self._query_engine.execute_query(
                    session=session,
                    entity_name=entity,
                    select_fields=select_fields,
                    filters=filters,
                    limit=limit,
                    group_by=group_by,
                    measures=measures,
                    sort=sort,
                )
                logger.info(f"[TOOL SUCCESS] query_data retrieved {len(records)} records for entity '{entity}'.")
                # Spec de requête conservée : les vues table/grid l'utilisent
                # pour la pagination serveur et l'export (mêmes filtres).
                query_spec = None
                if not (group_by or measures):
                    query_spec = {
                        "entity": entity,
                        "select": select_fields,
                        "filters": filters or [],
                        "sort": sort,
                    }
                observation_id = self._observation_store.put(entity, records, query=query_spec)
                warnings = self._select_field_warnings(entity, select_fields, records)
                warning_text = ""
                if warnings:
                    warning_text = " ATTENTION: " + warnings[0]["message"]
                return ToolResult(
                    status="success",
                    data={
                        "entity": entity,
                        "count": len(records),
                        "records": records,
                        "observation_id": observation_id,
                        **({"warnings": warnings} if warnings else {}),
                    },
                    message=(
                        f"{len(records)} record(s) retrieved. Pass 'observation_id' "
                        f"('{observation_id}') to render_view to display them without "
                        "copying rows." + warning_text
                    ),
                )
        except Exception as exc:
            logger.exception(f"[TOOL EXECUTION EXCEPTION] query_data failed for entity '{entity}': {exc}")
            return ToolResult(
                status="error",
                error_code="QUERY_EXECUTION_ERROR",
                message=f"Failed to execute query for entity '{entity}': {exc}",
            )

    def _select_field_warnings(
        self,
        entity: str,
        select_fields: list[str] | None,
        records: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Detect select fields that were silently dropped by the engine."""
        if not select_fields or not records:
            return []
        entity_def = self._semantic_service.get_entity_details(entity)
        if entity_def is None:
            return []
        sample_keys: set[str] = set()
        for rec in records[:5]:
            sample_keys.update(rec.keys())
        missing = [f for f in select_fields if f not in sample_keys]
        if not missing:
            return []
        rels = sorted(entity_def.relationships.keys())
        available = sorted(entity_def.attributes.keys()) + rels + [f"{r}.nom" for r in rels]
        return [{
            "code": "UNKNOWN_SELECT_FIELDS",
            "fields": missing,
            "available_fields": available,
            "message": (
                f"Champs ignorés (inconnus pour '{entity}'): {', '.join(missing)}. "
                f"Champs disponibles: {', '.join(available) or 'aucun'}. "
                "Relancez query_data avec des champs valides."
            ),
        }]

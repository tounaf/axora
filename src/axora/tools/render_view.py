from typing import Any
from axora.tools.interface import ToolResult
from axora.tools.observation_store import ObservationStore, default_observation_store
from axora.views.registry import ViewRegistry


class RenderViewTool:
    """Generic tool allowing the agent or UI to construct an interactive view payload (table, chart, metrics).

    Accepts either inline `data` or an `observation_id` referencing records
    previously returned by query_data — the latter avoids copying rows
    through the LLM context and prevents fabricated view content.
    """

    def __init__(
        self,
        view_registry: ViewRegistry,
        observation_store: ObservationStore | None = None,
    ) -> None:
        self._view_registry = view_registry
        self._observation_store = observation_store or default_observation_store

    @property
    def name(self) -> str:
        return "render_view"

    @property
    def description(self) -> str:
        types = self._view_registry.list_types()
        return (
            f"Formats business data into a rich interactive UI component. "
            f"Supported view_types: {types}. For tables, provide records; for charts, provide series. "
            f"Prefer passing 'observation_id' from a query_data result instead of copying "
            f"records into 'data'."
        )

    @property
    def parameters_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "view_type": {
                    "type": "string",
                    "description": f"Target view type ({', '.join(self._view_registry.list_types())})",
                },
                "title": {
                    "type": "string",
                    "description": "Descriptive title for the view component",
                },
                "observation_id": {
                    "type": "string",
                    "description": (
                        "Id returned by query_data ('observation_id' field). The view is built "
                        "from those exact records — use this instead of copying rows into 'data'."
                    ),
                },
                "entity": {
                    "type": "string",
                    "description": "Entity name for display labeling (optional when using observation_id).",
                },
                "chart_type": {
                    "type": "string",
                    "enum": ["bar", "line", "area", "pie", "donut", "stacked_bar", "scatter", "heatmap"],
                    "description": "Chart subtype when view_type is 'chart' (default 'bar'; use 'line'/'area' for time series, 'pie'/'donut' for parts of a whole).",
                },
                "label_field": {
                    "type": "string",
                    "description": "Record column to use as chart category label (default: first non-numeric column).",
                },
                "value_field": {
                    "type": "string",
                    "description": (
                        "Record column to plot as the chart value when an observation contains "
                        "several measures (e.g. 'sum_total_amount' vs 'count'). Default: first "
                        "sum/avg/min/max measure, then 'count'."
                    ),
                },
                "start_field": {
                    "type": "string",
                    "description": "Date column for event start when view_type is 'calendar' (auto-detected otherwise).",
                },
                "end_field": {
                    "type": "string",
                    "description": "Date column for event end when view_type is 'calendar' (defaults to start_field).",
                },
                "title_field": {
                    "type": "string",
                    "description": "Column used as event title when view_type is 'calendar' (auto-detected otherwise).",
                },
                "group_field": {
                    "type": "string",
                    "description": "Record column used as Kanban columns when view_type is 'kanban' (status-like field, auto-detected otherwise).",
                },
                "diagram_type": {
                    "type": "string",
                    "description": "Diagram subtype when view_type is 'diagram' (flowchart, er, org, sequence, gantt, mindmap...).",
                },
                "source": {
                    "type": "string",
                    "description": (
                        "Mermaid source for view_type 'diagram' (e.g. 'flowchart TD', 'erDiagram', "
                        "'gantt' for timelines). Provide this instead of observation_id."
                    ),
                },
                "data": {
                    "type": "object",
                    "description": "Payload containing records, series, or metric cards (ignored when observation_id is provided).",
                },
            },
            "required": ["view_type"],
        }

    async def execute(self, arguments: dict[str, Any]) -> ToolResult:
        view_type = arguments.get("view_type", "table")
        title = arguments.get("title", "")
        entity_name = arguments.get("entity")
        chart_type = arguments.get("chart_type")
        label_field = arguments.get("label_field")
        value_field = arguments.get("value_field")
        data = arguments.get("data", {})
        observation_id = arguments.get("observation_id")
        diagram_type = arguments.get("diagram_type")
        source = arguments.get("source")
        start_field = arguments.get("start_field")
        end_field = arguments.get("end_field")
        title_field = arguments.get("title_field")
        group_field = arguments.get("group_field")

        if source or diagram_type:
            if not isinstance(data, dict):
                data = {}
            if source:
                data = {**data, "source": source}
            if diagram_type:
                data = {**data, "diagram_type": diagram_type}

        query_spec = None
        # Diagrams render from 'source', not stored records — don't let an
        # observation_id clobber the payload.
        if observation_id and view_type != "diagram":
            entry = self._observation_store.get(observation_id)
            if entry is None:
                return ToolResult(
                    status="error",
                    error_code="OBSERVATION_NOT_FOUND",
                    message=(
                        f"No stored query result for observation_id '{observation_id}'. "
                        "It may have expired — re-run the query_data call."
                    ),
                )
            data = entry["records"]
            entity_name = entity_name or entry["entity"]
            query_spec = entry.get("query")

        if not self._view_registry.has(view_type):
            return ToolResult(
                status="error",
                error_code="UNSUPPORTED_VIEW_TYPE",
                message=f"View type '{view_type}' is not registered. Available: {self._view_registry.list_types()}",
            )

        try:
            view_payload = self._view_registry.build_view(
                view_type,
                data,
                title=title,
                entity_name=entity_name,
                chart_type=chart_type,
                label_field=label_field,
                value_field=value_field,
                start_field=start_field,
                end_field=end_field,
                title_field=title_field,
                group_field=group_field,
                query=query_spec,
            )
            return ToolResult(
                status="success",
                data=view_payload.model_dump(),
                message=f"View '{view_type}' generated successfully.",
            )
        except Exception as exc:
            return ToolResult(
                status="error",
                error_code="VIEW_BUILDER_ERROR",
                message=f"Failed to build view '{view_type}': {exc}",
            )

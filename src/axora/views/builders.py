import re
import unicodedata
from typing import Any
from axora.semantic.service import SemanticModelService
from axora.views.interface import ColumnMetadata, ViewBuilderInterface, ViewPayload


def _humanize(key: str) -> str:
    """Turn 'zone_geographique_id' or 'RoleAssignment' into readable words."""
    spaced = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", key)
    words = spaced.replace("_", " ").strip()
    words = re.sub(r"\bid$", "", words).strip()
    return words.capitalize() if words else key


class DynamicTableViewBuilder(ViewBuilderInterface):
    """Dynamically generates a rich table view payload with inferred column data types from the semantic model."""

    def __init__(self, semantic_service: SemanticModelService) -> None:
        self._semantic = semantic_service

    @property
    def view_type(self) -> str:
        return "table"

    def _entity_display_name(self, entity_def, entity: str | None) -> str:
        if entity_def and entity_def.label:
            return entity_def.label
        return _humanize(entity) if entity else "Données"

    def build(self, data: Any, entity_name: str | None = None, title: str | None = None, description: str | None = None, query: dict[str, Any] | None = None, **kwargs: Any) -> ViewPayload:
        records: list[dict[str, Any]] = data if isinstance(data, list) else data.get("records", []) if isinstance(data, dict) else []
        entity = entity_name or (data.get("entity") if isinstance(data, dict) else "Données")

        entity_def = self._semantic.get_entity_details(entity) if entity else None

        columns: list[ColumnMetadata] = []
        if records:
            # Clés = union des ~10 premières lignes : `_photo_url` n'existe
            # que sur les enregistrements illustrés — sans ça la colonne
            # photo disparaîtrait dès que la 1ʳᵉ ligne n'a pas d'image.
            keys: list[str] = []
            seen_keys: set[str] = set()
            for rec in records[:10]:
                if isinstance(rec, dict):
                    for k in rec.keys():
                        if k not in seen_keys:
                            seen_keys.add(k)
                            keys.append(k)
            for key in keys:
                skip = {"id"}
                if entity_def:
                    skip.add(entity_def.storage.id)
                    skip.add(f"{entity_def.storage.table}_id")
                # Clés pointées (ex. 'employe.nom') = chemins techniques
                # d'enrichissement pour tri/filtres — pas des colonnes.
                if "." in key:
                    continue
                if key in skip:
                    continue

                attr_def = entity_def.attributes.get(key) if entity_def else None

                # Determine data type dynamically
                column_label = (
                    "Photo" if key == "_photo_url"
                    else (attr_def.label if attr_def else None)
                    or _humanize(key)
                )
                if attr_def and attr_def.allowed_values:
                    data_type = "badge"
                else:
                    # Échantillon = première valeur non nulle des ~10 lignes
                    # (les clés viennent de l'union — records[0] peut manquer la clé)
                    sample = next(
                        (rec.get(key) for rec in records[:10]
                         if isinstance(rec, dict) and rec.get(key) is not None),
                        None,
                    )
                    if isinstance(sample, list):
                        data_type = "tags"
                    elif attr_def and attr_def.type == "date":
                        data_type = "date"
                    elif isinstance(sample, (int, float)) and not isinstance(sample, bool):
                        data_type = "number"
                    else:
                        data_type = "string"

                columns.append(ColumnMetadata(key=key, label=column_label, data_type=data_type, sortable=True))

        display_name = self._entity_display_name(entity_def, entity if entity != "Données" else None)
        # AX-16 : expose l'id d'enregistrement pour les vues interactives —
        # copie des lignes pour ne pas muter l'observation partagée.
        rid_key = entity_def.storage.id if entity_def else "id"
        rows = []
        for rec in records:
            if not isinstance(rec, dict):
                rows.append(rec)
                continue
            rid = rec.get(rid_key) or rec.get("id")
            rows.append({**rec, "__rid": rid} if rid else dict(rec))
        return ViewPayload(
            view_type="table",
            title=title or f"Liste — {display_name}",
            description=description or f"{len(records)} enregistrement(s) trouvé(s)",
            data={
                "entity": entity,
                "columns": [col.model_dump() for col in columns],
                "rows": rows,
                "total_count": len(records),
                # Spec de requête d'origine → pagination serveur + export
                # côté client (absent pour les données inline ou agrégats).
                **({"query": query} if query else {}),
            },
        )


_DIAGRAM_TYPES = {"flowchart", "er", "org", "sequence", "graph", "gantt", "timeline", "mindmap", "pie"}
_GRID_ROLES = {"title", "subtitle", "badge", "image", "meta"}


class DynamicChartViewBuilder(ViewBuilderInterface):
    """Generates charts (bar, pie/camembert, donut, line/courbe temporelle) dynamically from aggregated data."""

    @property
    def view_type(self) -> str:
        return "chart"

    def build(
        self,
        data: Any,
        chart_type: str = "bar",  # "bar", "pie", "donut", "line", "area", "stacked_bar", "scatter", "heatmap"
        title: str = "Statistiques",
        description: str | None = None,
        x_label: str = "Catégorie",
        y_label: str = "Valeur",
        label_field: str | None = None,
        value_field: str | None = None,
        **kwargs: Any
    ) -> ViewPayload:
        chart_type = chart_type or "bar"
        raw_series = data if isinstance(data, list) else data.get("series", []) if isinstance(data, dict) else []
        raw_groups = data.get("series_groups", []) if isinstance(data, dict) else []

        palette = [
            "#1d4ed8", "#0284c7", "#10b981", "#f59e0b",
            "#8b5cf6", "#ec4899", "#14b8a6", "#f97316",
        ]

        measure_prefixes = ("sum_", "avg_", "min_", "max_")

        def is_measure_key(key: str) -> bool:
            return key == "count" or key.startswith(measure_prefixes)

        formatted_series = []
        for idx, item in enumerate(raw_series):
            if isinstance(item, dict):
                # Label : label_field explicite, sinon première chaîne hors colonnes de mesure.
                label_key = label_field if (label_field and label_field in item) else None
                if label_key is None:
                    str_keys = [k for k, v in item.items() if isinstance(v, str)]
                    label_key = next((k for k in str_keys if not is_measure_key(k)), str_keys[0] if str_keys else None)
                label = item[label_key] if label_key is not None else f"Item {idx + 1}"

                # Value : value_field explicite, sinon mesure (sum/avg/min/max →
                # value/total → count → premier numérique hors label).
                val = DynamicChartViewBuilder._as_number(item[value_field]) if value_field and value_field in item else None
                if val is None:
                    for prefix in measure_prefixes:
                        for key, v in item.items():
                            if key.startswith(prefix):
                                val = DynamicChartViewBuilder._as_number(v)
                                if val is not None:
                                    break
                        if val is not None:
                            break
                if val is None:
                    for key in ("value", "total", "count"):
                        if key in item:
                            val = DynamicChartViewBuilder._as_number(item[key])
                            if val is not None:
                                break
                if val is None:
                    for key, v in item.items():
                        if key == label_key:
                            continue
                        val = DynamicChartViewBuilder._as_number(v)
                        if val is not None:
                            break
                if val is None:
                    val = 0
                color = item.get("color") or palette[idx % len(palette)]
                formatted_series.append({
                    "label": str(label),
                    "value": float(val),
                    "color": color,
                })

        # Multi-series groups (stacked_bar, scatter, line multi-lignes) — V2
        formatted_groups = []
        for g_idx, group in enumerate(raw_groups):
            if not isinstance(group, dict):
                continue
            points = []
            for p_idx, point in enumerate(group.get("points", []) or []):
                if isinstance(point, dict):
                    x = point.get("x", point.get("label", p_idx))
                    y = point.get("y", point.get("value", 0))
                    points.append({"x": str(x), "y": float(y) if isinstance(y, (int, float)) else 0})
            formatted_groups.append({
                "name": str(group.get("name") or f"Série {g_idx + 1}"),
                "color": group.get("color") or palette[g_idx % len(palette)],
                "points": points,
            })

        return ViewPayload(
            view_type="chart",
            title=title,
            description=description,
            data={
                "chart_type": chart_type,
                "x_label": x_label,
                "y_label": y_label,
                "series": formatted_series,
                "series_groups": formatted_groups,
                "total": sum(s["value"] for s in formatted_series),
            },
        )

    @staticmethod
    def _as_number(value: Any) -> float | None:
        if isinstance(value, bool):
            return None
        if isinstance(value, (int, float)):
            return float(value)
        if isinstance(value, str):
            try:
                return float(value.replace(" ", "").replace(",", "."))
            except ValueError:
                return None
        return None

class DynamicMetricCardsBuilder(ViewBuilderInterface):
    """Generates dynamic KPI indicator tiles with values, trends, and status indicators."""

    @property
    def view_type(self) -> str:
        return "metric_cards"

    def build(
        self,
        data: Any,
        title: str = "Indicateurs Clés (KPI)",
        description: str | None = None,
        **kwargs: Any
    ) -> ViewPayload:
        raw_cards = data if isinstance(data, list) else data.get("cards", []) if isinstance(data, dict) else []

        formatted_cards = []
        for idx, item in enumerate(raw_cards):
            if isinstance(item, dict):
                label = item.get("label") or item.get("title") or f"Indicateur {idx + 1}"
                val = item.get("value") or item.get("metric") or "0"
                desc = item.get("description") or item.get("subtitle")
                trend = item.get("trend")
                status = item.get("status") or item.get("trend_type") or "neutral"

                formatted_cards.append({
                    "label": str(label),
                    "value": str(val),
                    "description": str(desc) if desc else None,
                    "trend": str(trend) if trend else None,
                    "status": status if status in ("neutral", "success", "warning", "danger") else "neutral",
                })

        return ViewPayload(
            view_type="metric_cards",
            title=title,
            description=description,
            data={"cards": formatted_cards},
        )


class DiagramViewBuilder(ViewBuilderInterface):
    """Renders business diagrams (Mermaid source or nodes/edges graph).

    The LLM supplies a Mermaid `source` string for flowchart/er/org/
    sequence diagrams, or `nodes`/`edges` for free-form graphs rendered
    by a graph engine. The frontend validates and renders; invalid
    Mermaid falls back to displaying the source.
    """

    @property
    def view_type(self) -> str:
        return "diagram"

    def build(
        self,
        data: Any,
        diagram_type: str = "flowchart",
        title: str = "Diagramme",
        description: str | None = None,
        **kwargs: Any
    ) -> ViewPayload:
        if not isinstance(data, dict):
            data = {}

        dtype = str(data.get("diagram_type") or diagram_type or "flowchart")
        if dtype not in _DIAGRAM_TYPES:
            dtype = "flowchart"

        payload: dict[str, Any] = {"diagram_type": dtype}
        source = data.get("source")
        if source:
            payload["source"] = str(source)
        if dtype == "graph":
            payload["nodes"] = data.get("nodes") or []
            payload["edges"] = data.get("edges") or []

        return ViewPayload(
            view_type="diagram",
            title=title or str(data.get("title") or "Diagramme"),
            description=description,
            data=payload,
        )


class DynamicGridViewBuilder(ViewBuilderInterface):
    """Renders records as a responsive card grid for visual browsing.

    Accepts either raw records (columns/roles deduced) or an explicit
    {columns: [{key,label,role}], rows: [...]} payload. Each card is
    resolved to {title, subtitle, badges, meta, image} for simple
    frontend rendering.
    """

    _TITLE_KEYS = ("nom", "name", "title", "libelle", "prenom", "label")
    _IMAGE_KEYS = ("image", "photo", "img", "avatar", "picture", "url")

    def __init__(self, semantic_service: SemanticModelService | None = None) -> None:
        self._semantic = semantic_service

    @property
    def view_type(self) -> str:
        return "grid"

    def _deduce_columns(self, records: list[dict[str, Any]], entity: str | None) -> list[dict[str, Any]]:
        if not records:
            return []
        entity_def = self._semantic.get_entity_details(entity) if (self._semantic and entity) else None
        skip_keys = {"id"}
        if entity_def:
            skip_keys.add(entity_def.storage.id)
            skip_keys.add(f"{entity_def.storage.table}_id")
        # Union des clés des ~10 premières lignes : `_photo_url` n'existe
        # que sur les enregistrements illustrés — sinon la colonne image
        # disparaît dès que la 1ʳᵉ carte n'a pas de photo.
        seen: set[str] = set()
        merged: dict[str, Any] = {}
        for rec in records[:10]:
            if not isinstance(rec, dict):
                continue
            for k, v in rec.items():
                if k not in seen and "." not in k:
                    seen.add(k)
                    merged[k] = v
        columns = []
        title_used = False
        for key, value in merged.items():
            if key in skip_keys:
                continue
            key_lower = key.lower()
            attr_def = entity_def.attributes.get(key) if entity_def else None
            role = "meta"
            if not title_used and isinstance(value, str) and key_lower in self._TITLE_KEYS:
                role, title_used = "title", True
            elif any(tok in key_lower for tok in self._IMAGE_KEYS):
                role = "image"
            elif attr_def and attr_def.allowed_values:
                role = "badge"
            elif isinstance(value, list):
                role = "badge"
            columns.append({
                "key": key,
                "label": (attr_def.label if attr_def and attr_def.label else None) or _humanize(key),
                "role": role,
            })
        # Fallback: first string column becomes title
        if not title_used:
            for col in columns:
                if col["role"] == "meta":
                    first_val = records[0].get(col["key"])
                    if isinstance(first_val, str):
                        col["role"] = "title"
                        break
        return columns

    @staticmethod
    def _cell_text(value: Any) -> str:
        if value is None:
            return ""
        if isinstance(value, (dict, list)):
            return ""
        return str(value)

    def build(
        self,
        data: Any,
        title: str = "Grille",
        description: str | None = None,
        entity_name: str | None = None,
        query: dict[str, Any] | None = None,
        **kwargs: Any
    ) -> ViewPayload:
        records: list[dict[str, Any]] = []
        columns: list[dict[str, Any]] = []

        if isinstance(data, dict):
            records = data.get("rows") or data.get("records") or []
            columns = data.get("columns") or []
            entity_name = entity_name or data.get("entity")
        elif isinstance(data, list):
            records = data

        if not columns:
            columns = self._deduce_columns(records, entity_name)
        else:
            columns = [
                {**c, "role": c.get("role") if c.get("role") in _GRID_ROLES else "meta"}
                for c in columns if isinstance(c, dict) and c.get("key")
            ]

        entity_def = self._semantic.get_entity_details(entity_name) if (self._semantic and entity_name) else None
        rid_key = entity_def.storage.id if entity_def else "id"
        cards = []
        for rec in records:
            if not isinstance(rec, dict):
                continue
            card: dict[str, Any] = {"title": "", "subtitle": "", "badges": [], "meta": [], "image": None}
            badge_count = 0
            for col in columns:
                role = col.get("role", "meta")
                text = self._cell_text(rec.get(col["key"]))
                if not text:
                    continue
                if role == "title" and not card["title"]:
                    card["title"] = text
                elif role == "subtitle" and not card["subtitle"]:
                    card["subtitle"] = text
                elif role == "badge" and badge_count < 4:
                    card["badges"].append({"label": col.get("label") or col["key"], "value": text})
                    badge_count += 1
                elif role == "image" and not card["image"]:
                    card["image"] = text
                elif role == "meta":
                    card["meta"].append({"label": col.get("label") or col["key"], "value": text})
            if not card["title"]:
                # First non-empty meta value as fallback title
                card["title"] = next((m["value"] for m in card["meta"]), "Enregistrement")
            # AX-16 : vues interactives — id + entité pour ouvrir l'édition.
            card["record_id"] = rec.get(rid_key) or rec.get("id")
            card["record"] = rec
            cards.append(card)

        return ViewPayload(
            view_type="grid",
            title=title,
            description=description or f"{len(cards)} élément(s)",
            data={
                "cards": cards,
                "total_count": len(cards),
                "entity": entity_name,
                # AX-16 : données brutes pour re-rendu interactif après CRUD
                "records": records,
                "columns": columns,
                "id_column": (entity_def.storage.id if entity_def else "id"),
                **({"query": query} if query else {}),
            },
        )


class DynamicCalendarViewBuilder(ViewBuilderInterface):
    """Renders dated records as calendar events (congés, planning,
    événements, échéances…).

    Auto-détection :
    - start/end : 1er/2e attribut de type date|datetime du manifeste
      (ou clés heuristiques date*/debut/fin/start/end), surchargeable
      via start_field/end_field.
    - title : valeur d'affichage de la 1ʳᵉ relation many-to-one, sinon
      1er attribut string, sinon label entité + id.
    - kind : 1er attribut à allowed_values → couleur du (statut…).
    """

    _DATE_TYPES = {"date", "datetime", "timestamp"}
    _DATE_KEY_RE = re.compile(r"date|debut|fin|start|end|echeance|deadline|jour", re.I)

    def __init__(self, semantic_service: SemanticModelService | None = None) -> None:
        self._semantic = semantic_service

    @property
    def view_type(self) -> str:
        return "calendar"

    @staticmethod
    def _norm_date(value: Any) -> str | None:
        """ISO date (YYYY-MM-DD) depuis str/date/datetime ; None si invalide."""
        if value is None:
            return None
        s = str(value)
        m = re.match(r"(\d{4}-\d{2}-\d{2})", s)
        return m.group(1) if m else None

    def _pick_fields(self, records: list[dict], entity_def) -> tuple[str | None, str | None]:
        keys = [k for r in records[:5] if isinstance(r, dict) for k in r.keys()]
        keys = list(dict.fromkeys(keys))
        date_keys = [k for k in keys if "." not in k and self._DATE_KEY_RE.search(k)]
        if entity_def:
            typed = [k for k, a in entity_def.attributes.items()
                     if a.type in self._DATE_TYPES]
            if typed:
                return typed[0], (typed[1] if len(typed) > 1 else None)
        if date_keys:
            return date_keys[0], (date_keys[1] if len(date_keys) > 1 else None)
        return None, None

    def _title_for(self, rec: dict, entity_def, kind_key: str | None,
                   rel_names: list[str]) -> str:
        # 1) affichage de relation (ex. employe → « Tovo Andria »)
        for rn in rel_names:
            v = rec.get(rn)
            if v:
                return str(v)
        # 2) premier attribut string non-date/non-kind
        skip = {kind_key, "id"} | {k for k in rec if "." in k}
        for k, v in rec.items():
            if k in skip or v is None or isinstance(v, (dict, list)):
                continue
            if self._norm_date(v) and self._DATE_KEY_RE.search(k):
                continue
            s = str(v).strip()
            if s:
                return s
        return "Événement"

    def _detail_for(self, rec: dict, entity_def, used: set[str]) -> str:
        parts = []
        for k, v in rec.items():
            if k in used or "." in k or v is None or isinstance(v, (dict, list)):
                continue
            s = str(v).strip()
            if s and len(s) < 80:
                parts.append(s)
            if len(parts) >= 3:
                break
        return " · ".join(parts)

    def build(
        self,
        data: Any,
        title: str = "Calendrier",
        description: str | None = None,
        entity_name: str | None = None,
        start_field: str | None = None,
        end_field: str | None = None,
        title_field: str | None = None,
        query: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> ViewPayload:
        records: list[dict[str, Any]] = []
        if isinstance(data, dict):
            records = data.get("rows") or data.get("records") or []
            entity_name = entity_name or data.get("entity")
        elif isinstance(data, list):
            records = data

        entity_def = (
            self._semantic.get_entity_details(entity_name)
            if (self._semantic and entity_name) else None
        )
        rel_names = list(entity_def.relationships.keys()) if entity_def else []

        auto_start, auto_end = self._pick_fields(records, entity_def)
        start_field = start_field or auto_start
        end_field = end_field or auto_end

        # kind = attribut à allowed_values prioritairement nommé
        # statut/status/état (couleur parlante), sinon le 1er trouvé.
        kind_key = None
        if entity_def:
            allowed = [k for k, a in entity_def.attributes.items() if a.allowed_values]
            kind_key = next(
                (k for k in allowed if re.search(r"statut|status|etat|state|phase", k, re.I)),
                allowed[0] if allowed else None,
            )
        if not kind_key:
            kind_key = next(
                (k for k in (records[0].keys() if records else [])
                 if not "." in k and k not in (start_field, end_field)), None)

        rid_key = entity_def.storage.id if entity_def else "id"
        events = []
        for rec in records:
            if not isinstance(rec, dict):
                continue
            start = self._norm_date(rec.get(start_field)) if start_field else None
            if not start:
                continue
            end = self._norm_date(rec.get(end_field)) if end_field else start
            if end and end < start:
                end = start
            kind = str(rec.get(kind_key)) if kind_key and rec.get(kind_key) is not None else None
            used = {start_field, end_field, kind_key, rid_key}
            title_txt = title_field and rec.get(title_field) or self._title_for(rec, entity_def, kind_key, rel_names)
            ev = {
                "id": str(rec.get(rid_key) or rec.get("id") or ""),
                "title": str(title_txt),
                "start": start,
                "end": end or start,
                "kind": kind,
                "photo": rec.get("_photo_url"),
                "detail": self._detail_for(rec, entity_def, used | {title_field} if title_field else used),
                "record_id": rec.get(rid_key) or rec.get("id"),
                "record": rec,
            }
            events.append(ev)

        events.sort(key=lambda e: (e["start"], e["end"]))
        entity_label = (
            (entity_def.label if entity_def and entity_def.label else None)
            or _humanize(entity_name) if entity_name else "Événements"
        )
        return ViewPayload(
            view_type="calendar",
            title=title or f"Calendrier — {entity_label}",
            description=description or f"{len(events)} événement(s)",
            data={
                "events": events,
                "entity": entity_name,
                "id_column": rid_key,
                "fields": {"start": start_field, "end": end_field,
                           "kind": kind_key, "title": title_field},
                "records": records,
                **({"query": query} if query else {}),
            },
        )


class DynamicKanbanViewBuilder(DynamicCalendarViewBuilder):
    """Renders records as a Kanban board — one column per value of a
    status-like field (tickets, user stories, tâches, pipeline…).

    Auto-détection :
    - group_field : attribut à allowed_values nommé statut/status/état/
      phase/étape en priorité, sinon 1er allowed_values, surchargeable
      via group_field.
    - title : attribut nommé titre/title/sujet/nom… sinon affichage de
      relation, sinon 1er attribut string.
    - badges : autres attributs à allowed_values (priorité…).
    - meta : attributs number/date (story points, échéances…).
    """

    _TITLE_KEY_RE = re.compile(
        r"^(titre|title|sujet|intitule|objet|nom|name|libelle|summary|resume)$", re.I)
    _GROUP_KEY_RE = re.compile(
        r"statut|status|etat|state|phase|etape|colonne|kanban|stage", re.I)

    @property
    def view_type(self) -> str:
        return "kanban"

    _BADGE_KEY_RE = re.compile(r"priorite|priority|severite|urgence|categorie|type", re.I)
    # Ordre « workflow » pour les colonnes sans allowed_values :
    # backlog → à faire → en cours → en revue → terminé → annulé.
    _COL_RANK = [
        (0, r"backlog|todo|a faire|nouveau|new|open|ouvert"),
        (1, r"en cours|in progress|doing|actif"),
        (2, r"revue|review|test|qa|validation"),
        (3, r"termine|done|finished|clos|livre|complete|resolu"),
        (4, r"annul|supprime|rejet|archive|cancel|trash"),
    ]

    def _pick_group_field(self, entity_def, records) -> str | None:
        if entity_def:
            allowed = [k for k, a in entity_def.attributes.items() if a.allowed_values]
            named = [k for k in allowed if self._GROUP_KEY_RE.search(k)]
            if named:
                return named[0]
            if allowed:
                return allowed[0]
            # Pas d'allowed_values : attribut string nommé statut/état/phase…
            for k, a in entity_def.attributes.items():
                if a.type in ("string", "text") and self._GROUP_KEY_RE.search(k):
                    return k
            # Repli : 1er attribut string non-date présent dans les données
            keys = [k for r in records[:5] if isinstance(r, dict) for k in r.keys()]
            for k in dict.fromkeys(keys):
                if "." in k or k == "id":
                    continue
                attr = entity_def.attributes.get(k)
                if attr and attr.type in ("string", "text"):
                    return k
        keys = [k for r in records[:5] if isinstance(r, dict) for k in r.keys()]
        return next((k for k in dict.fromkeys(keys)
                     if "." not in k and k != "id"), None)

    @classmethod
    def _col_rank(cls, key: str) -> tuple[int, str]:
        s = unicodedata.normalize("NFD", str(key).lower())
        s = "".join(c for c in s if not unicodedata.combining(c))
        for rank, pattern in cls._COL_RANK:
            if re.search(pattern, s):
                return rank, key
        return 3, key

    def _pick_title_attr(self, entity_def, rec: dict, group_field: str | None,
                         rel_names: list[str]) -> str | None:
        if entity_def:
            for k in entity_def.attributes:
                if k != group_field and self._TITLE_KEY_RE.match(k):
                    return k
        for k in rec.keys():
            if "." not in k and k != group_field and k != "id" \
                    and self._TITLE_KEY_RE.match(k):
                return k
        return None

    def _card_for(self, rec: dict, entity_def, fields: dict,
                  rel_names: list[str], rid_key: str) -> dict[str, Any]:
        title_attr = fields.get("title")
        title = ""
        if title_attr and rec.get(title_attr):
            title = str(rec[title_attr])
        if not title:
            title = self._title_for(rec, entity_def, fields.get("group"), rel_names)
        badges = []
        for b in fields.get("badges", []):
            v = rec.get(b["key"])
            if v is not None and str(v).strip():
                badges.append({"label": b["label"], "value": str(v)})
        meta = []
        for m in fields.get("meta", []):
            v = rec.get(m["key"])
            if v is not None and str(v).strip():
                meta.append({"label": m["label"], "value": str(v)})
        return {
            "title": title,
            "badges": badges[:3],
            "meta": meta[:4],
            "image": rec.get("_photo_url"),
            "group": str(rec.get(fields["group"])) if rec.get(fields["group"]) is not None else "",
            "record_id": rec.get(rid_key) or rec.get("id"),
            "record": rec,
        }

    def build(
        self,
        data: Any,
        title: str = "Kanban",
        description: str | None = None,
        entity_name: str | None = None,
        group_field: str | None = None,
        title_field: str | None = None,
        query: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> ViewPayload:
        records: list[dict[str, Any]] = []
        if isinstance(data, dict):
            records = data.get("rows") or data.get("records") or []
            entity_name = entity_name or data.get("entity")
        elif isinstance(data, list):
            records = data

        entity_def = (
            self._semantic.get_entity_details(entity_name)
            if (self._semantic and entity_name) else None
        )
        rel_names = list(entity_def.relationships.keys()) if entity_def else []
        group_field = group_field or self._pick_group_field(entity_def, records)
        if not group_field:
            return ViewPayload(
                view_type="kanban",
                title=title,
                description=description or "Aucun champ de regroupement disponible",
                data={"columns": [], "entity": entity_name, "records": records,
                      "fields": {"group": None},
                      **({"query": query} if query else {})},
            )

        title_attr = title_field or self._pick_title_attr(
            entity_def, records[0] if records else {}, group_field, rel_names)

        # badges = autres allowed_values ou priorités ; meta = number/date
        badges, meta = [], []
        if entity_def:
            for k, a in entity_def.attributes.items():
                if k == group_field:
                    continue
                label = a.label or _humanize(k)
                if a.allowed_values or self._BADGE_KEY_RE.search(k):
                    badges.append({"key": k, "label": label})
                elif a.type in ("number", "integer", "float", "decimal", "date", "datetime"):
                    meta.append({"key": k, "label": label})
        badges = badges[:3]
        meta = meta[:4]
        fields = {"group": group_field, "title": title_attr,
                  "badges": badges, "meta": meta}

        rid_key = entity_def.storage.id if entity_def else "id"
        # Colonnes : ordre des allowed_values du manifeste, puis extras triés
        allowed_values = []
        if entity_def and group_field in entity_def.attributes:
            allowed_values = list(entity_def.attributes[group_field].allowed_values or [])
        cards_by_group: dict[str, list[dict[str, Any]]] = {}
        for rec in records:
            if not isinstance(rec, dict):
                continue
            card = self._card_for(rec, entity_def, fields, rel_names, rid_key)
            cards_by_group.setdefault(card["group"], []).append(card)

        seen = set(allowed_values)
        extras = sorted((k for k in cards_by_group if k and k not in seen),
                        key=self._col_rank)
        column_order = [str(v) for v in allowed_values] + extras + ([""] if "" in cards_by_group else [])
        columns = []
        for key in column_order:
            cards = cards_by_group.get(key, [])
            columns.append({
                "key": key,
                "label": key if key else "—",
                "count": len(cards),
                "cards": cards,
            })

        entity_label = (
            (entity_def.label if entity_def and entity_def.label else None)
            or _humanize(entity_name) if entity_name else "Éléments"
        )
        group_label = _humanize(group_field)
        return ViewPayload(
            view_type="kanban",
            title=title or f"Kanban — {entity_label}",
            description=description or f"{len(records)} élément(s) · {group_label}",
            data={
                "columns": columns,
                "entity": entity_name,
                "id_column": rid_key,
                "fields": fields,
                "column_order": column_order,
                # AX-16 : données brutes pour re-rendu interactif après CRUD
                "records": records,
                **({"query": query} if query else {}),
            },
        )

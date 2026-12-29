from typing import Any
from sqlalchemy import Boolean, Column, Date, DateTime, Integer, MetaData, Numeric, String, Table, Text
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.types import TypeDecorator, CHAR
import uuid
from axora.semantic.service import SemanticModelService


class GUID(TypeDecorator):
    """Platform-independent GUID type. Uses PostgreSQL's UUID type, otherwise uses CHAR(36), storing stringified UUID."""
    impl = CHAR(36)
    cache_ok = True

    def load_dialect_impl(self, dialect):
        if dialect.name == "postgresql":
            return dialect.type_descriptor(PG_UUID(as_uuid=True))
        else:
            return dialect.type_descriptor(CHAR(36))

    def process_bind_param(self, value, dialect):
        if value is None:
            return value
        if dialect.name == "postgresql":
            return str(value)
        else:
            if isinstance(value, uuid.UUID):
                return str(value)
            return str(uuid.UUID(str(value)))

    def process_result_value(self, value, dialect):
        if value is None:
            return value
        if dialect.name == "postgresql":
            return value
        else:
            if isinstance(value, uuid.UUID):
                return str(value)
            return str(uuid.UUID(str(value)))


class DynamicSchema:
    """Isolated SQLAlchemy schema context for one semantic model.

    Multi-tenant (AX-12) : chaque tenant possède sa propre instance
    (MetaData + registry de tables) — deux manifestes différents ne
    peuvent plus se marcher dessus. L'instance par défaut reste globale
    pour les flux single-tenant (CLI, tests, installs autonomes).
    """

    def __init__(self) -> None:
        self.metadata = MetaData()
        self.tables: dict[str, Table] = {}

    def build(self, semantic_service: SemanticModelService) -> dict[str, Table]:
        """Dynamically builds SQLAlchemy Table instances directly from the Semantic Model Manifest."""
        self.tables.clear()
        self.metadata.clear()

        # Pass 1: Declare all tables with primary key, attributes, and relationship foreign keys
        for entity_name in semantic_service.get_entity_names():
            entity_def = semantic_service.get_entity_details(entity_name)
            if not entity_def:
                continue

            table_name = entity_def.storage.table
            if table_name in self.tables:
                continue

            added_cols = set()
            columns = []

            # Primary key type comes from the semantic manifest.
            pk_name = entity_def.storage.id
            pk_type = _column_type(entity_def.storage.id_type)
            columns.append(Column(pk_name, pk_type, primary_key=True, quote=True))
            added_cols.add(pk_name)

            # Dynamic Attributes
            for attr_name, attr_def in entity_def.attributes.items():
                col_name = attr_def.column
                if col_name in added_cols:
                    continue

                columns.append(
                    Column(col_name, _column_type(attr_def.type), nullable=True, quote=True)
                )

                added_cols.add(col_name)

            # Dynamic Relational Foreign Key Columns (e.g., paroisse_id, zone_geographique_id)
            for rel_name, rel_def in entity_def.relationships.items():
                if rel_def.cardinality in ("many-to-one", "one-to-one"):
                    target_entity_def = semantic_service.get_entity_details(rel_def.target)
                    if target_entity_def:
                        fk_type = _column_type(target_entity_def.storage.id_type)
                        if rel_def.column:
                            fk_columns = (rel_def.column,)
                        else:
                            fk_columns = (
                                f"{target_entity_def.storage.table}_id",
                                f"{rel_name}_id",
                            )
                        for fk in fk_columns:
                            if fk not in added_cols:
                                columns.append(Column(fk, fk_type, nullable=True, quote=True))
                                added_cols.add(fk)

            table_obj = Table(table_name, self.metadata, *columns, quote=True, extend_existing=True)
            self.tables[table_name] = table_obj

        return self.tables

    def get_table(self, table_name: str, semantic_service: SemanticModelService) -> Table:
        """Retrieves or dynamically builds a SQLAlchemy Table by table name."""
        if table_name not in self.tables:
            self.build(semantic_service)
        if table_name not in self.tables:
            raise ValueError(f"Dynamic table for '{table_name}' could not be generated from semantic model.")
        return self.tables[table_name]


# Shared SQLAlchemy MetaData (default single-tenant schema)
metadata = MetaData()

# Registry storing dynamically generated SQLAlchemy Table objects (default single-tenant schema)
DYNAMIC_TABLES: dict[str, Table] = {}

# Default global schema — bound to the module-level `metadata`/`DYNAMIC_TABLES`
# for backwards compatibility with CLI, seeds, migrations and tests.
_default_schema = DynamicSchema()
_default_schema.metadata = metadata
_default_schema.tables = DYNAMIC_TABLES


def build_dynamic_tables(semantic_service: SemanticModelService) -> dict[str, Table]:
    """Dynamically builds SQLAlchemy Table instances directly from the Semantic Model Manifest."""
    return _default_schema.build(semantic_service)


def _column_type(semantic_type: str):
    if semantic_type in ("uuid", "guid"):
        return GUID
    if semantic_type == "integer":
        return Integer
    if semantic_type in ("number", "numeric"):
        return Numeric
    if semantic_type == "boolean":
        return Boolean
    if semantic_type == "date":
        return Date
    if semantic_type in ("datetime", "timestamp"):
        return DateTime
    if semantic_type == "text":
        return Text
    return String(255)


def get_dynamic_table(table_name: str, semantic_service: SemanticModelService, schema: DynamicSchema | None = None) -> Table:
    """Retrieves or dynamically builds a SQLAlchemy Table by table name."""
    target = schema or _default_schema
    return target.get_table(table_name, semantic_service)

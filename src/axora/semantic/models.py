from typing import Literal
from pydantic import BaseModel, Field


class AttributeDefinition(BaseModel):
    column: str
    type: str
    description: str | None = None
    label: str | None = None
    allowed_values: list[str] | None = None
    # AX-17 : true = attribut métier conservé en base/vues mais masqué
    # des formulaires d'édition (codes techniques, champs dérivés…)
    hidden: bool = False


class RelationshipDefinition(BaseModel):
    target: str
    cardinality: Literal["one-to-one", "one-to-many", "many-to-one", "many-to-many"]
    through: str | None = None
    column: str | None = None


class StorageDefinition(BaseModel):
    table: str
    id: str = "id"
    id_type: Literal["uuid", "integer", "number", "string"] = "uuid"


class EntityDefinition(BaseModel):
    description: str
    label: str | None = None
    storage: StorageDefinition
    attributes: dict[str, AttributeDefinition] = Field(default_factory=dict)
    synonyms: list[str] = Field(default_factory=list)
    relationships: dict[str, RelationshipDefinition] = Field(default_factory=dict)
    standard_types: list[str] | None = None


class BusinessRuleDefinition(BaseModel):
    id: str
    description: str


class SemanticModel(BaseModel):
    name: str
    version: str
    description: str
    entities: dict[str, EntityDefinition]
    business_rules: list[BusinessRuleDefinition] = Field(default_factory=list)


class EntityOverview(BaseModel):
    name: str
    label: str | None = None
    description: str
    synonyms: list[str]
    table: str | None = None

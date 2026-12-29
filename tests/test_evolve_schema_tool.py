import pytest, yaml
from axora.config import settings
from axora.tools.evolve_schema import EvolveSchemaTool

BASE = {
    "model": {
        "name": "test", "version": "1.0", "description": "d",
        "entities": {
            "Eleves": {
                "description": "Élève",
                "storage": {"table": "eleves", "id": "id", "id_type": "integer"},
                "attributes": {"nom": {"column": "nom", "type": "string"}},
                "synonyms": [], "relationships": {},
            },
        },
    }
}


@pytest.fixture
def manifest(tmp_path, monkeypatch):
    p = tmp_path / "m.yaml"
    p.write_text(yaml.safe_dump(BASE), encoding="utf-8")
    monkeypatch.setattr(settings, "SEMANTIC_MODEL_PATH", str(p))
    monkeypatch.setattr(settings, "SCHEMA_EVOLUTION_ENABLED", True)
    return p


@pytest.mark.asyncio
async def test_disabled_by_default(manifest, monkeypatch):
    monkeypatch.setattr(settings, "SCHEMA_EVOLUTION_ENABLED", False)
    out = await EvolveSchemaTool().execute({"changes": {"add_entities": {}}, "confirmed": True})
    assert out.status == "error" and out.error_code == "SCHEMA_EVOLUTION_DISABLED"


@pytest.mark.asyncio
async def test_additive_entity_and_versioning(manifest):
    out = await EvolveSchemaTool().execute({
        "changes": {"add_entities": {"Bourses": {
            "description": "Bourse d'études",
            "storage": {"table": "bourses", "id": "id", "id_type": "integer"},
            "attributes": {"montant": {"column": "montant", "type": "number"}},
            "synonyms": ["bourse"], "relationships": {},
        }}},
        "apply_to_db": False, "confirmed": True,
    })
    assert out.status == "success", out.message
    assert out.data["version"] == "1.1"
    new = yaml.safe_load(manifest.read_text())["model"]
    assert "Bourses" in new["entities"] and new["version"] == "1.1"
    # backup created
    assert list(manifest.parent.glob("*.versions/*.yaml"))


@pytest.mark.asyncio
async def test_rejects_duplicate_and_unknown_target(manifest):
    out = await EvolveSchemaTool().execute({
        "changes": {"add_entities": {"Eleves": {"description": "x", "storage": {"table": "e", "id": "id"}, "attributes": {}, "synonyms": [], "relationships": {}}}},
        "apply_to_db": False, "confirmed": True,
    })
    assert out.status == "error" and "already exists" in out.message

    out2 = await EvolveSchemaTool().execute({
        "changes": {"add_attributes": {"Ghost": {"x": {"column": "x", "type": "string"}}}},
        "apply_to_db": False, "confirmed": True,
    })
    assert out2.status == "error"

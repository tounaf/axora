import pytest
from axora.tools.design_model import DesignModelTool

VALID = {
    "name": "gestion_scolarite",
    "version": "1.0",
    "description": "Paiements de scolarité",
    "entities": {
        "Eleves": {
            "description": "Élève",
            "storage": {"table": "eleves", "id": "id", "id_type": "integer"},
            "attributes": {"nom": {"column": "nom", "type": "string"}},
            "synonyms": ["eleve"],
            "relationships": {},
        },
        "Paiements": {
            "description": "Paiement",
            "storage": {"table": "paiements", "id": "id", "id_type": "integer"},
            "attributes": {"montant": {"column": "montant", "type": "number"}},
            "synonyms": ["paiement"],
            "relationships": {
                "eleve": {"target": "Eleves", "cardinality": "many-to-one", "column": "eleve_id"}
            },
        },
    },
}


@pytest.mark.asyncio
async def test_design_model_validates_and_summarizes(tmp_path):
    tool = DesignModelTool()
    out = await tool.execute({"manifest": VALID, "save_path": str(tmp_path / "m.yaml"), "confirmed": True})
    assert out.status == "success"
    assert out.data["valid"] is True
    assert out.data["entity_count"] == 2
    assert out.data["saved_to"].endswith("m.yaml")
    names = [e["name"] for e in out.data["entities"]]
    assert names == ["Eleves", "Paiements"]


@pytest.mark.asyncio
async def test_design_model_rejects_unknown_relation_target():
    bad = {"model": {**VALID, "entities": {
        "A": {**VALID["entities"]["Eleves"], "relationships": {"x": {"target": "Ghost", "cardinality": "many-to-one"}}},
        "Paiements": VALID["entities"]["Paiements"],
    }}}
    out = await DesignModelTool().execute({"manifest": bad})
    assert out.status == "error"
    assert "Ghost" in out.message


@pytest.mark.asyncio
async def test_design_model_rejects_bad_type_and_missing_manifest():
    bad = {"model": {**VALID, "entities": {
        "A": {**VALID["entities"]["Eleves"], "attributes": {"x": {"column": "x", "type": "jsonb"}}},
    }}}
    out = await DesignModelTool().execute({"manifest": bad})
    assert out.status == "error"
    out2 = await DesignModelTool().execute({})
    assert out2.status == "error"


@pytest.mark.asyncio
async def test_design_model_accepts_yaml_string():
    yaml_str = "model:\n  name: m\n  version: '1.0'\n  description: d\n  entities: {}\n"
    out = await DesignModelTool().execute({"manifest": yaml_str})
    assert out.status == "success"

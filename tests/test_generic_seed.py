from axora.data.generic_seed import _sample_value, _topological_order
from axora.semantic.service import SemanticModelService
from pathlib import Path

def test_sample_values():
    assert _sample_value("integer", "E", "a", 2) == 21
    assert _sample_value("number", "E", "a", 1) == 15.0
    assert _sample_value("boolean", "E", "a", 1) is False
    assert _sample_value("date", "E", "a", 1).isoformat() == "2026-01-15"
    assert "Eleves" in _sample_value("string", "Eleves", "nom", 3)

def test_topological_order_respects_fks(tmp_path):
    yaml_content = """
model:
  name: t
  version: '1.0'
  description: d
  entities:
    Eleves:
      description: e
      storage: {table: eleves, id: id, id_type: integer}
      attributes: {}
      synonyms: []
      relationships:
        classe: {target: Classes, cardinality: many-to-one, column: classe_id}
    Classes:
      description: c
      storage: {table: classes, id: id, id_type: integer}
      attributes: {}
      synonyms: []
      relationships: {}
"""
    p = tmp_path / "m.yaml"; p.write_text(yaml_content)
    svc = SemanticModelService.from_yaml(p)
    order = _topological_order(svc)
    assert order.index("Classes") < order.index("Eleves")

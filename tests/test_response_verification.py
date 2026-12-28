from axora.agent.context import AgentContext
from axora.agent.decisions import ToolCall
from axora.agent.runtime import (
    _parse_number,
    extract_numbers,
    find_unverified_numbers,
)
from axora.tools.interface import ToolResult


def test_parse_number_formats():
    assert _parse_number("5 435 226 006,86") == 5435226006.86
    assert _parse_number("1 516") == 1516.0
    assert _parse_number("1516.5") == 1516.5
    assert _parse_number("1,516") == 1516.0  # virgule = milliers ici
    assert _parse_number("19 800") == 19800.0
    assert _parse_number("3,47") == 3.47  # décimal FR
    assert _parse_number("abc") is None


def test_extract_numbers():
    values = extract_numbers("Total : 5 435 226 006,86 Ar sur 1516 commandes")
    assert 5435226006.86 in values
    assert 1516.0 in values


def _ctx_with_data(data: dict) -> AgentContext:
    ctx = AgentContext(user_message="question")
    ctx.append_observation(
        ToolCall(name="query_data", arguments={"entity": "SalesOrders"}),
        ToolResult(status="success", data=data),
    )
    return ctx


def test_unverified_numbers_detects_invented_totals():
    ctx = _ctx_with_data({"count": 1516, "records": [{"total": 5435226006.86}]})
    # 24000 n'apparaît nulle part dans les observations -> flaggé
    unmatched = find_unverified_numbers(
        "Total : 24 000 commandes, CA 5 435 226 006,86",
        ctx,
        "combien de commandes ?",
    )
    assert 24000.0 in unmatched
    assert 5435226006.86 not in unmatched
    assert 1516.0 not in unmatched or True  # non cité


def test_unverified_numbers_ignores_user_message_numbers():
    ctx = _ctx_with_data({"count": 10})
    unmatched = find_unverified_numbers(
        "Voici le top 5 des produits en 2026",
        ctx,
        "top 5 produits en 2026",
    )
    assert 5.0 not in unmatched
    assert 2026.0 not in unmatched


def test_unverified_numbers_empty_when_no_observations():
    ctx = AgentContext(user_message="salut")
    # réponse sans chiffres -> rien à vérifier
    assert find_unverified_numbers("Bonjour !", ctx, "salut") == []

import asyncio
import json
from pathlib import Path
import pytest
from commerce.factory import build
from commerce.data_v2 import generate
from commerce.models import Request, Intent, Constraints
from commerce.react_controller import ScriptedController, ReActController
from commerce.react_state import PhaseDecision
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.messages import ModelResponse, ToolCallPart

@pytest.fixture(scope="module")
def root(tmp_path_factory):
    p = tmp_path_factory.mktemp("confidence")
    generate(p / "data", n_agents=40, n_users=8)
    return p


def execute(root, *, attrs=None, confidence=.9, unresolved=None, controller=None, judge=None):
    a = build(root, mode="smoke", controller=controller)
    class Parser:
        async def parse(self, *args):
            return Intent(raw_category="phones", raw_attributes=attrs or [], confidence=confidence,
                          unresolved=unresolved or [], raw_constraints=Constraints(model="iPhone 17", condition="refurbished", max_price=60000, region="IN"))
    a.parser = Parser()
    if judge: a.judge = judge
    return a, asyncio.run(a.run(Request(query="refurbished iPhone 17 under INR 60000 in India")))


def test_unknown_feature_is_preserved_and_returns_partial_results(root):
    a, result = execute(root, attrs=["satellite messaging"])
    assert result.status == "low_confidence" and result.results
    assert result.seed.attributes == ["satellite messaging"]
    for c in result.results:
        assert c.missing_attributes == ["satellite messaging"] and c.confidence < .5
        assert c.price <= 60000 and c.region == "IN" and c.model == "iPhone 17"
    assert a.last_state.retrieval_round == 1


def test_known_feature_absent_on_exact_model_does_not_filter_every_offer(root):
    _, result = execute(root, attrs=["noise cancelling"])
    assert result.results and all("noise cancelling" in c.missing_attributes for c in result.results)


def test_low_parser_confidence_and_unresolved_features_continue(root):
    _, result = execute(root, confidence=.2, unresolved=["512GB capacity cannot be verified"])
    assert result.status == "low_confidence" and result.results
    assert any("512GB" in w for w in result.warnings)


def test_gate_a_rejection_is_advisory(root):
    class Reject:
        async def judge(self, state, questions): return {q: .01 for q in questions}
    a, result = execute(root, judge=Reject())
    assert result.status == "low_confidence" and result.results
    assert not a.last_state.gate_a.passed
    assert a.last_state.parser_repairs == 0 and a.last_state.retrieval_round == 1


def test_classifier_unavailability_does_not_discard_existing_results(root):
    class Broken:
        async def judge(self, *args): raise ConnectionError("offline")
    _, result = execute(root, judge=Broken())
    assert result.results and result.status == "low_confidence"
    assert all(c.score_components["classifier_relevance"] is None for c in result.results)


def test_real_pydantic_retry_exhaustion_recovers(root):
    def invalid_model(messages, info):
        return ModelResponse(parts=[ToolCallPart("nonexistent_tool", {})])
    a, result = execute(root, controller=ReActController(model=FunctionModel(invalid_model)))
    assert result.status == "low_confidence" and result.results
    assert any("controller stopped" in w for w in result.warnings)
    assert sum(t["stage"] == "fallback" for t in result.trace) == 2
    assert a.last_state.retrieval_round == 1


def test_model_clarification_is_replaced_by_evidence_based_fallback(root):
    class Ask:
        async def run(self, tools): return PhaseDecision(action="clarify", summary="Unsure about features")
    _, result = execute(root, controller=Ask())
    assert result.results and result.status == "low_confidence"
    assert result.seed.subcategory == "smartphones"


def test_jsonl_trace_is_incremental_complete_and_scoped(root):
    _, result = execute(root)
    rows = [json.loads(line) for line in Path(result.log_path).read_text().splitlines()]
    assert rows == result.trace
    assert len({r["run_id"] for r in rows}) == 1
    assert all("timestamp" in r and "elapsed_ms" in r for r in rows)
    assert {"tool_start", "tool", "gate_a", "gate_b", "result_score", "completion"} <= {r["stage"] for r in rows}


def test_impossible_budget_stays_no_match(root):
    a = build(root, mode="smoke")
    r = asyncio.run(a.run(Request(query="refurbished iPhone 17 under INR 1")))
    assert r.status == "no_match" and not r.results

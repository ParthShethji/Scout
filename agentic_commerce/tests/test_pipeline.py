import asyncio
from pathlib import Path
import numpy as np
import pytest
from pydantic import ValidationError
from commerce.data import generate, NODE_FIELDS, EDGE_FIELDS, read_rows
from commerce.factory import build
from commerce.graph import CSVGraph
from commerce.llm import TevJudge, SmokeJudge, OllamaParser
from commerce.models import Request, Constraints, Clarification, Intent
from commerce.pipeline import merge_constraints, gate_b, make_seed, build_context


@pytest.fixture(scope="module")
def agent(tmp_path_factory):
    root = tmp_path_factory.mktemp("demo")
    generate(root / "data", 40)
    return build(root, mode="smoke", engine="pipeline")


def run(agent, query="white refurbished iPhone 17 under INR 60000 in India", **kwargs):
    return asyncio.run(agent.run(Request(query=query, **kwargs)))


def test_happy_path_and_explicit_constraints(agent):
    result = run(agent)
    assert result.status == "ready"
    assert result.results
    for c in result.results:
        assert c.model == "iPhone 17" and c.condition == "refurbished"
        assert c.color == "white" and c.price <= 60000
        assert c.region == "IN" and c.stock > 0
        assert c.vendor_id and c.agent_id
    assert result.seed.preferred_attributes
    assert result.context.similar_purchases
    assert all(agent.index.by_id[p["product_id"]]["category"] == "phones" for p in result.context.similar_purchases)
    assert result.seed.constraints.max_price == 60000


def test_pydantic_negative_and_nonfinite_money():
    for price in [-1, float("nan"), float("inf")]:
        with pytest.raises(ValidationError): Constraints(max_price=price)


def test_pydantic_inverted_range():
    with pytest.raises(ValidationError): Constraints(min_price=200, max_price=100)


def test_hard_price_intersection():
    c, provenance = merge_constraints(Constraints(max_price=60000), Constraints(max_price=50000), "IN")
    assert c.max_price == 50000
    assert provenance["max_price"] == "hard_intersection"


def test_conflicting_scalar_requires_clarification(agent):
    r = run(agent, constraints=Constraints(color="black"))
    assert r.status == "needs_clarification"
    assert not r.results


def test_no_match_is_not_relaxed(agent):
    r = run(agent, constraints=Constraints(max_price=1))
    assert r.status == "no_match"
    assert r.seed.constraints.max_price == 1 and not r.results


def test_brand_conflict(agent):
    r = run(agent, constraints=Constraints(excluded_brands=["Apple"]))
    assert r.status == "needs_clarification" and not r.results


def test_unknown_category(agent):
    assert run(agent, query="I want a telescope").status == "needs_clarification"


def test_unsupported_storage_not_silently_dropped(agent):
    assert run(agent, query="refurbished iPhone 17 512GB").status == "needs_clarification"


def test_exact_model_no_neighbor_drift(agent):
    r = run(agent, query="refurbished iPhone 17 Pro")
    assert r.status == "no_match" and not r.results


def test_currency_not_converted(agent):
    with pytest.raises(ValueError, match="INR"):
        Constraints(currency="USD")


def test_required_attributes_superset(agent):
    r = run(agent, query="noise cancelling bluetooth headphones under INR 80000")
    assert r.status == "ready"
    assert all({"noise cancelling", "bluetooth"} <= set(c.attributes) for c in r.results)


def test_unknown_attribute_requires_clarification(agent):
    r = run(agent, required_attributes=["teleportation"])
    assert r.status == "needs_clarification"


def test_graph_referential_integrity(agent):
    graph = agent.graph
    for kind, (sl, el, _) in EDGE_FIELDS.items():
        for r in graph.edges[kind]:
            assert r["start"] in graph.nodes[sl], (kind, r)
            assert r["end"] in graph.nodes[el], (kind, r)


def test_region_routes_filter_before_truncation(agent):
    r = run(agent, query="phones in India")
    assert r.status in ("ready", "no_match")
    assert all(c.region == "IN" for c in r.results)
    with pytest.raises(ValueError, match="IN"):
        Constraints(region="US")


def test_gate_b_rechecks_hard_fields(agent):
    r = run(agent)
    c = r.results[0].model_copy(update={"price": 900000, "color": "black"})
    report, accepted = asyncio.run(gate_b(Request(query="white refurbished iPhone 17 under 60000"), r.seed, r.context, [c], agent.index, SmokeJudge(), semantic_min=0, centroid_min=-1))
    assert not report.passed and not accepted
    assert not report.checks[0].constraints_ok


def test_single_result_discrimination_is_none(agent):
    r = run(agent, top_k=1)
    b = r.trace[-1]
    assert b["discrimination"] is None


def test_no_history_is_not_failure(agent):
    from commerce.models import UserContext
    from commerce.pipeline import context_fit
    r = run(agent)
    assert context_fit(r.results[0], UserContext(user_id="cold")) is None


def test_low_separation_is_advisory(agent):
    r = run(agent)
    cs = [c.model_copy(update={"semantic_fit": 0.9}) for c in r.results[:2]]
    b, accepted = asyncio.run(gate_b(Request(query="white refurbished iPhone 17"), r.seed, r.context, cs, agent.index, SmokeJudge(), semantic_min=0, centroid_min=-1))
    assert b.passed and b.discrimination == 0


def test_classifier_rejection_is_bounded_and_no_constraints_mutate(agent):
    class RejectResults(SmokeJudge):
        async def judge(self, state, questions):
            return {k: (0.01 if k == "relevant" else 0.99) for k in questions}
    original = agent.judge
    agent.judge = RejectResults()
    try: r = run(agent)
    finally: agent.judge = original
    assert r.status == "validation_failed" and not r.results
    retries = [t for t in r.trace if t["stage"] == "gate_b"]
    assert len(retries) == 3
    assert len({t["seed_sha256"] for t in retries}) == 1
    assert [t["pool_size"] for t in retries] == [30, 70, 120]


def test_gate_a_repair_once_then_clarifies(agent):
    class RejectAll(SmokeJudge):
        async def judge(self, state, questions): return {k: 0.1 for k in questions}
    original = agent.judge
    agent.judge = RejectAll()
    try: r = run(agent)
    finally: agent.judge = original
    assert r.status == "needs_clarification"
    assert len([t for t in r.trace if t["stage"] == "gate_a"]) == 2
    assert not [t for t in r.trace if t["stage"] == "gate_b"]


def test_tev_uses_systemone_and_noul_contract():
    calls = []
    def transport(url, payload):
        calls.append((url, payload))
        return {"answers": {"supported": {"noul": 0.82}}, "model": "tev1:0.8b"}
    judge = TevJudge(transport=transport)
    result = asyncio.run(judge.judge({"query": "phone"}, {"supported": "Is this about a phone?"}))
    assert result == {"supported": 0.82}
    assert calls[0][0].endswith("/v1/systemone")
    assert calls[0][1]["questions"]["supported"]["type"] == "noul"


@pytest.mark.parametrize("value", [True, "0.9", None, 2, -0.1, float("nan")])
def test_tev_rejects_invalid_probabilities(value):
    judge = TevJudge(transport=lambda *_: {"answers": {"supported": {"noul": value}}})
    with pytest.raises((ValueError, ValidationError)):
        asyncio.run(judge.judge({}, {"supported": "Supported?"}))


def test_tev_rejects_missing_answer():
    judge = TevJudge(transport=lambda *_: {"answers": {}})
    with pytest.raises(ValueError): asyncio.run(judge.judge({}, {"supported": "Supported?"}))


def test_pydantic_ai_native_output_wiring():
    pytest.importorskip("pydantic_ai")
    from pydantic_ai.models.test import TestModel
    parser = OllamaParser()
    expected = Intent(raw_category="phones", raw_constraints=Constraints(model="iPhone 17", brand="Apple"), confidence=0.9)
    with parser.agent.override(model=TestModel(custom_output_text=expected.model_dump_json(), profile={"supports_json_schema_output": True})):
        parsed = asyncio.run(parser.parse("iPhone 17"))
    assert parsed == expected


def test_attribute_index_and_aliases(agent):
    assert agent.index.resolve("anc", "attribute")[0] == "noise cancelling"
    assert agent.index.resolve("smartphone", "category")[0] == "phones"
    assert agent.index.attribute_search("noise cancelling", 1)[0]["attribute"] == "noise cancelling"

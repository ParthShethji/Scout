import asyncio
import json
import hashlib
from pathlib import Path
import pytest
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.messages import ModelResponse, ToolCallPart, ToolReturnPart, UserPromptPart
from commerce.data_v2 import generate
from commerce.factory import build
from commerce.models import Request, Intent, Constraints, Clarification
from commerce.graph_tools import GraphTools, CONTEXT_TOOLS, RETRIEVAL_TOOLS
from commerce.react_controller import ReActController, ScriptedController
from commerce.react_state import DiscoveryState, PhaseDecision
from commerce.llm import SmokeJudge


@pytest.fixture(scope="module")
def root(tmp_path_factory):
    path = tmp_path_factory.mktemp("react")
    generate(path / "data", n_agents=40, n_users=8)
    return path


def agent(root, controller=None):
    return build(root, mode="smoke", controller=controller)


def run(a, query="white refurbished iPhone 17 under INR 60000 in India", **kw):
    return asyncio.run(a.run(Request(query=query, **kw)))


def tool_model(messages, info):
    """Deterministic model simulator: verifies real Pydantic AI tool-loop mechanics."""
    prompt = next(p.content for m in messages for p in m.parts if isinstance(p, UserPromptPart))
    state = json.loads(prompt.split("\n/no_think")[0])
    observations = [p for m in messages for p in m.parts if isinstance(p, ToolReturnPart)]
    tools = {t.name for t in info.function_tools}
    if state["phase"] == "investigate":
        assert tools == CONTEXT_TOOLS
        if not observations: name, args = "lookup_taxonomy", {"query": state["intent"]["raw_category"]}
        elif observations[-1].tool_name == "lookup_taxonomy": name, args = "select_taxonomy", {"category_id": observations[-1].content[0]["id"]}
        elif observations[-1].tool_name == "select_taxonomy": name, args = "get_user_context", {"user_id": state["user_id"]}
        elif observations[-1].tool_name == "get_user_context": name, args = "propose_seed", {}
        else: name, args = info.output_tools[0].name, {"action": "seed_ready", "summary": "Observed taxonomy and history support this seed."}
    else:
        assert tools == RETRIEVAL_TOOLS
        if not observations:
            if "headphones" in state["query"]: name, args = "find_marketplace_agents", {"limit": 10}
            else: name, args = "semantic_search", {"query": state["query"], "top_k": 20}
        elif observations[-1].tool_name == "find_marketplace_agents":
            name, args = "retrieve_products", {"agent_ids": [r["id"] for r in observations[-1].content], "top_k": 20}
        elif observations[-1].tool_name in ("retrieve_products", "semantic_search"):
            name, args = "expand_attributes", {"product_ids": [r["product_id"] for r in observations[-1].content["items"][:3]]}
        else: name, args = info.output_tools[0].name, {"action": "candidates_ready", "summary": "Retrieved offers and inspected their graph attributes."}
    return ModelResponse(parts=[ToolCallPart(name, args)])


def test_real_pydantic_ai_tool_loop_product_first(root):
    a = agent(root, ReActController(model=FunctionModel(tool_model)))
    r = run(a)
    assert r.status == "ready", r.message
    calls = [t["tool"] for t in r.trace if t["stage"] == "tool"]
    assert "semantic_search" in calls and "expand_attributes" in calls
    assert "find_marketplace_agents" not in calls
    assert r.seed.category == "electronics" and r.seed.subcategory == "smartphones"


def test_real_pydantic_ai_tool_loop_agent_first(root):
    a = agent(root, ReActController(model=FunctionModel(tool_model)))
    r = run(a, "noise cancelling bluetooth headphones under INR 80000")
    assert r.status == "ready", r.message
    calls = [t["tool"] for t in r.trace if t["stage"] == "tool"]
    assert "find_marketplace_agents" in calls and "retrieve_products" in calls
    assert "semantic_search" not in calls


def test_state_graph_required_gates(root):
    r = run(agent(root))
    assert [t["node"] for t in r.trace if t["stage"] == "state"] == ["parse", "investigate", "gate_a", "retrieve", "gate_b", "done"]


def test_taxonomy_ambiguity_and_extension(root, tmp_path):
    a = agent(root)
    with pytest.raises(Clarification): a.taxonomy.resolve("storage")
    assert a.taxonomy.resolve("storage", "computing")["id"] == "computing/storage"
    assert a.taxonomy.resolve("storage", "furniture")["id"] == "furniture/storage"
    from commerce.taxonomy import Taxonomy
    p = tmp_path / "taxonomy.json"
    p.write_text(json.dumps({"parts": [f"part_{i}" for i in range(1200)]}))
    extended = Taxonomy(a.index.encoder, p)
    assert len(extended.leaves) == 1200 and extended.resolve("parts/part_1199")


def prepared_tools(root):
    a = agent(root)
    r = run(a)
    s = a.last_state
    s.phase = "retrieve"
    return a, GraphTools(s, a.graph, a.index, a.taxonomy)


def test_hard_filters_survive_search_query_drift(root):
    a, t = prepared_tools(root)
    t.state.candidates = {}
    t.call("semantic_search", query="new black Samsung phone with no price limit", top_k=50)
    assert t.state.candidates
    for c in t.state.candidates.values():
        assert c.model == "iPhone 17" and c.condition == "refurbished" and c.color == "white" and c.price <= 60000


def test_tool_visibility_and_gate_enforcement(root):
    a = agent(root)
    s = DiscoveryState(request=Request(query="phone"), phase="investigate")
    t = GraphTools(s, a.graph, a.index, a.taxonomy)
    with pytest.raises(Clarification): t.call("semantic_search", query="phone")
    s.phase = "retrieve"
    with pytest.raises(Clarification): t.call("semantic_search", query="phone")


def test_own_user_only_and_duration_unknown(root):
    a, t = prepared_tools(root)
    t.state.phase = "investigate"
    t.state.seed_hash = None
    with pytest.raises(Clarification): t.call("get_purchase_history", user_id="user_001")
    assert t.call("get_decision_duration", user_id="user_demo", product_id="product_0000_0")["seconds"] == 3600
    assert t.call("get_decision_duration", user_id="user_demo", product_id="missing")["known"] is False


def test_similarity_has_real_peers(root):
    a, t = prepared_tools(root)
    t.state.phase = "investigate"; t.state.seed_hash = None
    rows = t.call("find_similar_users", user_id="user_demo")
    assert rows and all(r["user_id"] != "user_demo" and 0 < r["score"] <= 1 for r in rows)


def test_classifier_rejection_returns_low_confidence_without_retry(root):
    class RecordingController(ScriptedController):
        def __init__(self): self.feedback = []
        async def run(self, tools):
            self.feedback.append((tools.state.phase, list(tools.state.feedback)))
            return await super().run(tools)
    class RejectFirstRound(SmokeJudge):
        def __init__(self): self.n = 0
        async def judge(self, state, questions):
            if "relevant" in questions:
                self.n += 1
                return {"relevant": 0.01 if self.n <= 15 else 0.99}
            return await super().judge(state, questions)
    controller = RecordingController()
    a = agent(root, controller); a.judge = RejectFirstRound()
    r = run(a)
    assert r.status == "low_confidence" and r.results
    assert sum(phase == "retrieve" for phase, _ in controller.feedback) == 1
    assert all(c.confidence < .5 for c in r.results)
    hashes = {t["seed_sha256"] for t in r.trace if t["stage"] == "gate_b"}
    assert len(hashes) == 1
    assert len([t for t in r.trace if t["stage"] == "gate_b"]) <= 3


def test_no_invented_preference_or_fabricated_agent_ids(root):
    a, t = prepared_tools(root)
    with pytest.raises(Clarification): t.call("retrieve_products", agent_ids=["nonexistent"])
    t.state.phase = "investigate"; t.state.seed_hash = None
    seed = t.call("propose_seed", preferred_attributes=["teleportation"])
    assert "teleportation" not in seed["preferred_attributes"]
    assert any("without history evidence" in w for w in t.state.warnings)


def test_cannot_finish_without_evidence(root):
    a, t = prepared_tools(root)
    t.state.candidates = {}
    decision = PhaseDecision(action="candidates_ready", summary="I think there are offers")
    ReActController.validate(t, decision)
    assert t.state.candidates  # actual search supplies evidence before completion
    assert decision.action == "candidates_ready"


def test_budget_and_seed_immutability(root):
    a, t = prepared_tools(root)
    t.budget = t.state.tool_calls
    with pytest.raises(RuntimeError): t.call("hybrid_search", query="phone")
    t.budget += 10
    t.state.seed.constraints.max_price = 900000
    with pytest.raises(RuntimeError): t.call("hybrid_search", query="phone")


def test_valid_but_empty_taxonomy_returns_no_match(root):
    class SofaParser:
        async def parse(self, *args): return Intent(raw_category="furniture", raw_subcategory="sofas", confidence=1)
    a = agent(root); a.parser = SofaParser()
    assert run(a, "I want a sofa").status == "no_match"


def test_taxonomy_edges_and_checkpoints(root):
    a = agent(root); r = run(a)
    base = a.graph.base
    assert len(base.edges["CHILD_OF"]) == len(a.taxonomy.leaves)
    for e in base.edges["CHILD_OF"]:
        assert base.nodes["Category"][e["start"]]["parent_id"] == e["end"]
    files = list((root / "outputs/checkpoints").glob("*.json"))
    assert files
    assert all(json.loads(f.read_text())["phase"] == "done" for f in files)

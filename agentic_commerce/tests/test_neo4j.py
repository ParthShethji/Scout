"""Set TEST_NEO4J=1 after starting local Neo4j to run real DB parity tests."""
import os
from pathlib import Path
import pytest
from commerce.graph import Neo4jGraph, CSVGraph

pytestmark = pytest.mark.skipif(os.getenv("TEST_NEO4J") != "1", reason="requires running Neo4j")


def test_import_counts_idempotency_and_route_parity():
    root = Path(__file__).resolve().parents[1] / "data"
    real, reference = Neo4jGraph(root), CSVGraph(root)
    try:
        real.import_csv()
        before = real.query("MATCH (n) RETURN count(n) AS count")[0]["count"]
        relationships = real.query("MATCH ()-[r]->() RETURN count(r) AS count")[0]["count"]
        real.import_csv()
        assert real.query("MATCH (n) RETURN count(n) AS count")[0]["count"] == before
        assert real.query("MATCH ()-[r]->() RETURN count(r) AS count")[0]["count"] == relationships
        assert before == sum(len(v) for v in reference.nodes.values())
        assert relationships == sum(len(v) for v in reference.edges.values())
        assert len(real.catalog()) == len(reference.catalog())
        ids = ["product_0000_0", "product_0001_0", "product_0002_0"]
        key = lambda r: (r["product_id"], r["agent_id"], r["region"])
        assert sorted(map(key, real.routes(ids, "IN"))) == sorted(map(key, reference.routes(ids, "IN")))
        assert sorted(map(key, real.routes(ids, "US"))) == sorted(map(key, reference.routes(ids, "US")))
        live_h, ref_h = real.history("user_demo", "electronics/smartphones"), reference.history("user_demo", "electronics/smartphones")
        assert live_h["reviews"]
        assert sorted(live_h["reviews"], key=lambda r: (r["review_id"], r["attribute"])) == sorted(ref_h["reviews"], key=lambda r: (r["review_id"], r["attribute"]))
    finally: real.close()


def test_react_tools_live_csv_parity():
    import hashlib
    from commerce.taxonomy import HierarchicalGraph, Taxonomy
    from commerce.search import SearchIndex, SmokeEncoder
    from commerce.react_state import DiscoveryState
    from commerce.models import Request, Intent, Constraints
    from commerce.graph_tools import GraphTools
    root = Path(__file__).resolve().parents[1] / "data"
    raw = Neo4jGraph(root)
    try:
        raw.import_csv()
        tools = []
        for base in [raw, CSVGraph(root)]:
            graph = HierarchicalGraph(base)
            encoder = SmokeEncoder()
            index = SearchIndex(graph, encoder)
            state = DiscoveryState(request=Request(query="white refurbished iPhone 17"), phase="investigate",
                                   intent=Intent(raw_category="phones", raw_constraints=Constraints(model="iPhone 17", brand="Apple", color="white", condition="refurbished"), confidence=1))
            t = GraphTools(state, graph, index, Taxonomy(encoder, root / "taxonomy.json"))
            t.call("select_taxonomy", category_id="electronics/smartphones")
            t.call("get_user_context", user_id="user_demo")
            tools.append(t)
        for name, args in [("get_purchase_history", {"user_id":"user_demo"}), ("get_decision_duration", {"user_id":"user_demo", "product_id":"product_0000_0"}), ("find_similar_users", {"user_id":"user_demo"})]:
            assert tools[0].call(name, **args) == tools[1].call(name, **args)
        for t in tools:
            t.call("propose_seed")
            t.state.seed_hash = hashlib.sha256(t.state.seed.model_dump_json().encode()).hexdigest()
            t.state.phase = "retrieve"
        a, b = [t.call("find_marketplace_agents", limit=10) for t in tools]
        assert a == b and a
        for t in tools:
            t.call("retrieve_products", agent_ids=[r["id"] for r in a], top_k=20)
        assert set(tools[0].state.candidates) == set(tools[1].state.candidates)
        ids = [c.product_id for c in tools[0].state.candidates.values()][:3]
        a, b = [t.call("expand_attributes", product_ids=ids) for t in tools]
        assert {k:sorted(x["id"] for x in v) for k,v in a.items()} == {k:sorted(x["id"] for x in v) for k,v in b.items()}
    finally: raw.close()

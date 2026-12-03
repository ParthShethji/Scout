"""Precreate a hierarchical graph from deterministic fictional fixtures."""
import json
import random
from pathlib import Path
from .data import generate as generate_v1, NODE_FIELDS, EDGE_FIELDS, write_csv
from .taxonomy import TAXONOMY, ALIASES

# The shared importer recognizes these additions; old fixture generation writes empty files for them.
EDGE_FIELDS["CHILD_OF"] = ("Category", "Category", [])


def generate(root, n_agents=1200, n_users=40, taxonomy_path=None):
    root = Path(root)
    tree = json.loads(Path(taxonomy_path).read_text()) if taxonomy_path else TAXONOMY
    for leaf in ["smartphones", "headphones", "laptops", "cameras"]:
        if leaf not in tree.get("electronics", []): raise ValueError("The fixture catalog requires electronics/" + leaf)
    nodes, edges = generate_v1(root, n_agents)
    nodes["Category"] = [{"id": parent, "name": parent, "parent_id": ""} for parent in tree]
    for parent, children in tree.items():
        for child in children:
            cid = f"{parent}/{child}"
            nodes["Category"].append({"id": cid, "name": child, "parent_id": parent, "aliases": [a for a, target in ALIASES.items() if target == cid]})
            edges["CHILD_OF"].append({"start": cid, "end": parent})
    for kind in ["IN_CATEGORY", "SEARCH_CATEGORY"]:
        for e in edges[kind]:
            e["end"] = "electronics/" + ("smartphones" if e["end"] == "phones" else e["end"])
    from .catalog_expansion import extend_graph, expanded_categories
    # Custom taxonomy fixtures need not contain the expansion.
    if all(set(leaves) <= set(tree.get(parent, [])) for parent, leaves in expanded_categories().items()):
        extend_graph(nodes, edges)
    # Additional fictional users make similar-user queries nontrivial.
    profiles = json.loads((root / "users.json").read_text())
    rng = random.Random(72)
    products = nodes["Product"][:n_agents * 3]
    for i in range(1, n_users):
        uid = f"user_{i:03}"
        aid = f"ua_{uid}"
        nodes["User"].append({"id": uid, "name": f"Synthetic Shopper {i}", "created_at": "2026-01-01T00:00:00Z"})
        nodes["UserAgent"].append({"id": aid, "name": f"Shopper agent {i}"})
        edges["ACTS_FOR"].append({"start": aid, "end": uid})
        profiles[uid] = {"id": uid, "name": f"Synthetic Shopper {i}", "default_region": "IN", "currency": "INR", "agent_id": aid, "synthetic": True}
        for p in rng.sample(products, min(6, len(products))):
            edges["PURCHASED"].append({"start": uid, "end": p["id"], "purchased_at": "2026-09-15T11:00:00Z", "first_seen_at": "2026-09-15T10:00:00Z", "decision_duration_seconds": 3600, "price_paid": p["price"], "quantity": 1})
    for label, fields in NODE_FIELDS.items():
        write_csv(root / "nodes" / f"{label}.csv", fields + [":LABEL"], [{**r, "": label} for r in nodes[label]])
    for kind, (start_label, end_label, props) in EDGE_FIELDS.items():
        write_csv(root / "relationships" / f"{kind}.csv", [f"start:START_ID({start_label})", f"end:END_ID({end_label})", *props, ":TYPE"], [{**r, "": kind} for r in edges[kind]])
    (root / "users.json").write_text(json.dumps(profiles, indent=2))
    (root / "taxonomy.json").write_text(json.dumps(tree, indent=2))
    (root / "manifest.json").write_text(json.dumps({"version": 4, "synthetic": True, "nodes": {k: len(v) for k, v in nodes.items()}, "relationships": {k: len(v) for k, v in edges.items()}, "inventory_coverage": "Four original electronics leaves plus 1,000 new leaves with ten synthetic offers each when using the default taxonomy.", "embedding_note": "Computed in live mode; no fabricated vectors shipped."}, indent=2))
    return nodes, edges


if __name__ == "__main__":
    import argparse
    p = argparse.ArgumentParser()
    p.add_argument("--root", default="data")
    p.add_argument("--agents", type=int, default=1200)
    p.add_argument("--users", type=int, default=40)
    p.add_argument("--taxonomy", default=None, help="Curated JSON taxonomy to import; must retain the four populated electronics leaves")
    a = p.parse_args()
    generate(a.root, a.agents, a.users, a.taxonomy)

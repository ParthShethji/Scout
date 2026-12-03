"""Deterministic, explicitly fictional catalog; Neo4j admin-compatible CSVs."""
import csv
import json
import random
from pathlib import Path

CATEGORIES = {
    "phones": ["phone", "smartphone", "smartphones", "mobile", "iphone"],
    "headphones": ["headphone", "headset", "earphones"],
    "laptops": ["laptop", "notebook", "computer"],
    "cameras": ["camera", "digital camera"],
}
ATTRIBUTES = {
    "good camera": ["camera quality", "great camera", "photography"],
    "security": ["secure", "privacy", "secure phone"],
    "battery life": ["long battery", "long battery life", "battery"],
    "noise cancelling": ["anc", "noise cancellation", "active noise cancellation"],
    "bluetooth": ["wireless", "bluetooth connectivity"],
    "lightweight": ["light weight", "portable"],
    "repairable": ["repairability", "easy to repair"],
    "water resistant": ["water resistance", "waterproof"],
    "fast processor": ["performance", "fast", "speed"],
    "high resolution": ["high-res", "sharp images"],
}
NODE_FIELDS = {
    "User": ["id:ID(User)", "name", "created_at"],
    "UserAgent": ["id:ID(UserAgent)", "name"],
    "Product": ["id:ID(Product)", "title", "description", "price:float", "stock:int", "brand", "model", "condition", "color", "currency", "subcategory", "embedding:float[]"],
    "Review": ["id:ID(Review)", "text", "rating:float", "created_at", "embedding:float[]"],
    "Attribute": ["id:ID(Attribute)", "name", "type", "aliases:string[]", "embedding:float[]"],
    "Vendor": ["id:ID(Vendor)", "name", "rating:float"],
    "MarketplaceAgent": ["id:ID(MarketplaceAgent)", "name", "region", "reputation:float"],
    "Category": ["id:ID(Category)", "name", "parent_id", "aliases:string[]", "embedding:float[]"],
    "Policy": ["id:ID(Policy)", "type", "terms"],
    "Region": ["id:ID(Region)", "name"],
    "SearchEvent": ["id:ID(SearchEvent)", "query", "created_at", "embedding:float[]"],
}
EDGE_FIELDS = {
    "CHILD_OF": ("Category", "Category", []),
    "ACTS_FOR": ("UserAgent", "User", []),
    "WROTE": ("User", "Review", ["created_at"]),
    "PURCHASED": ("User", "Product", ["purchased_at", "first_seen_at", "decision_duration_seconds:int", "price_paid:float", "quantity:int"]),
    "VIEWED": ("User", "Product", ["viewed_at", "duration_seconds:int"]),
    "ABOUT": ("Review", "Product", []),
    "MENTIONS": ("Review", "Attribute", ["sentiment:float", "confidence:float"]),
    "HAS_ATTRIBUTE": ("Product", "Attribute", ["weight:float"]),
    "SOLD_BY": ("Product", "Vendor", ["since", "price:float"]),
    "SELLS": ("MarketplaceAgent", "Product", []),
    "OPERATES_IN": ("MarketplaceAgent", "Region", []),
    "HAS_POLICY": ("MarketplaceAgent", "Policy", []),
    "IN_CATEGORY": ("Product", "Category", []),
    "SUPPLIED_BY": ("Vendor", "MarketplaceAgent", []),
    "SEARCHED": ("User", "SearchEvent", []),
    "SEARCH_CATEGORY": ("SearchEvent", "Category", []),
}


def write_csv(path, fields, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        for row in rows:
            output = {}
            for header in fields:
                key = header.split(":")[0]
                value = row.get(key, "")
                if isinstance(value, list):
                    value = ";".join(map(str, value))
                output[header] = value
            writer.writerow(output)


def generate(root, n_agents=1200):
    root = Path(root)
    rng = random.Random(42)
    nodes = {label: [] for label in NODE_FIELDS}
    edges = {kind: [] for kind in EDGE_FIELDS}
    def edge(kind, start, end, **props):
        edges[kind].append({"start": start, "end": end, **props})
    nodes["User"] = [{"id": "user_demo", "name": "Demo Shopper", "created_at": "2025-01-01T00:00:00Z"}]
    nodes["UserAgent"] = [{"id": "ua_user_demo", "name": "Demo Shopper discovery agent"}]
    edge("ACTS_FOR", "ua_user_demo", "user_demo")
    nodes["Category"] = [{"id": x, "name": x, "aliases": aliases} for x, aliases in CATEGORIES.items()]
    nodes["Attribute"] = [{"id": x, "name": x, "type": "feature", "aliases": aliases} for x, aliases in ATTRIBUTES.items()]
    nodes["Region"] = [{"id": x, "name": y} for x, y in [("IN", "India"), ("US", "United States"), ("GB", "United Kingdom")]]
    nodes["Policy"] = [{"id": "returns_7", "type": "returns", "terms": "Synthetic policy: returns within 7 days"}, {"id": "warranty_6", "type": "warranty", "terms": "Synthetic policy: 6 month limited warranty"}]
    templates = {
        "phones": [("Apple", "iPhone 17"), ("Apple", "iPhone 16"), ("Samsung", "Galaxy S25"), ("Google", "Pixel 9")],
        "headphones": [("Sony", "WH-1000XM5"), ("Bose", "QuietComfort"), ("Sennheiser", "Momentum 4")],
        "laptops": [("Lenovo", "ThinkPad T14"), ("Apple", "MacBook Air"), ("Dell", "Latitude 5440")],
        "cameras": [("Canon", "EOS R50"), ("Sony", "Alpha 6400"), ("Nikon", "Z50")],
    }
    feature_map = {"phones": ["good camera", "security", "battery life", "water resistant"], "headphones": ["noise cancelling", "bluetooth", "battery life", "lightweight"], "laptops": ["fast processor", "security", "battery life", "repairable"], "cameras": ["high resolution", "lightweight", "battery life"]}
    subcategories = {"phones": "smartphone", "headphones": "over-ear", "laptops": "ultrabook", "cameras": "mirrorless"}
    for i in range(n_agents):
        aid, vid = f"agent_{i:04}", f"vendor_{i:04}"
        region = "IN" if i < 12 else rng.choices(["IN", "US", "GB"], [0.7, 0.2, 0.1])[0]
        rep = round(rng.uniform(3.2, 5), 2)
        nodes["Vendor"].append({"id": vid, "name": f"Synthetic Vendor {i:04}", "rating": rep})
        nodes["MarketplaceAgent"].append({"id": aid, "name": f"Vendor Agent {i:04}", "region": region, "reputation": rep})
        edge("SUPPLIED_BY", vid, aid)
        edge("OPERATES_IN", aid, region)
        for policy in ["returns_7", "warranty_6"]:
            edge("HAS_POLICY", aid, policy)
        for j in range(3):
            cat = list(templates)[(i + j) % 4]
            brand, model = rng.choice(templates[cat])
            attrs = feature_map[cat][:3] + (feature_map[cat][3:] if i % 2 else [])
            condition, color = rng.choice(["new", "refurbished", "used"]), rng.choice(["white", "black", "blue"])
            price = float(rng.randrange(15000, 80000, 500))
            stock = rng.randint(0, 12)
            if i < 8 and j == 0:
                cat, brand, model, condition, color = "phones", "Apple", "iPhone 17", "refurbished", "white"
                price, stock, attrs = 46000 + i * 1500, 5, feature_map[cat][:3]
                if i == 3: color = "black"
                if i == 4: condition = "new"
                if i == 5: stock = 0
                if i == 6: model = "iPhone 16"
                if i == 7: price = 99000
            pid = f"product_{i:04}_{j}"
            title = f"{model} {condition} {color}"
            nodes["Product"].append({"id": pid, "title": title, "description": f"SYNTHETIC catalog offer. {brand} {title}. Category {cat}. Features: {', '.join(attrs)}.", "price": price, "stock": stock, "brand": brand, "model": model, "condition": condition, "color": color, "currency": "INR", "subcategory": subcategories[cat]})
            edge("IN_CATEGORY", pid, cat)
            edge("SELLS", aid, pid)
            edge("SOLD_BY", pid, vid, since="2025-01-01", price=price)
            for attr in attrs:
                edge("HAS_ATTRIBUTE", pid, attr, weight=1.0)
    # History shares Product IDs with the marketplace, preventing duplicate identity.
    for idx, p in enumerate(nodes["Product"][:24]):
        pid = p["id"]
        edge("VIEWED", "user_demo", pid, viewed_at=f"2026-09-{idx + 1:02}T09:00:00Z", duration_seconds=40 + idx * 3)
        if idx >= 12: continue
        edge("PURCHASED", "user_demo", pid, purchased_at=f"2026-09-{idx + 1:02}T10:00:00Z", first_seen_at=f"2026-09-{idx + 1:02}T09:00:00Z", decision_duration_seconds=3600, price_paid=p["price"], quantity=1)
        rid = f"review_{idx:03}"
        rating = 2 if idx % 5 == 4 else 5
        nodes["Review"].append({"id": rid, "text": "I liked the battery life and security." if rating == 5 else "Battery life disappointed me.", "rating": rating, "created_at": "2026-09-28T10:00:00Z"})
        edge("WROTE", "user_demo", rid, created_at="2026-09-28T10:00:00Z")
        edge("ABOUT", rid, pid)
        edge("MENTIONS", rid, "battery life", sentiment=1.0 if rating == 5 else -1.0, confidence=0.95)
        if rating == 5: edge("MENTIONS", rid, "security", sentiment=0.9, confidence=0.9)
    for i, (query, cat) in enumerate([("refurbished phone with security and good camera", "phones"), ("noise cancelling headphones", "headphones"), ("phone with long battery life", "phones")]):
        sid = f"search_{i}"
        nodes["SearchEvent"].append({"id": sid, "query": query, "created_at": "2026-09-29T12:00:00Z"})
        edge("SEARCHED", "user_demo", sid)
        edge("SEARCH_CATEGORY", sid, cat)
    for label, fields in NODE_FIELDS.items():
        write_csv(root / "nodes" / f"{label}.csv", fields + [":LABEL"], [{**r, "": label} for r in nodes[label]])
    for kind, (start_label, end_label, props) in EDGE_FIELDS.items():
        fields = [f"start:START_ID({start_label})", f"end:END_ID({end_label})", *props, ":TYPE"]
        write_csv(root / "relationships" / f"{kind}.csv", fields, [{**r, "": kind} for r in edges[kind]])
    (root / "users.json").write_text(json.dumps({"user_demo": {"id": "user_demo", "name": "Demo Shopper", "default_region": "IN", "currency": "INR", "agent_id": "ua_user_demo", "synthetic": True}}, indent=2))
    (root / "manifest.json").write_text(json.dumps({"synthetic": True, "seed": 42, "nodes": {k: len(v) for k, v in nodes.items()}, "relationships": {k: len(v) for k, v in edges.items()}, "embedding_note": "Blank until semantic indexing. No fabricated vectors.", "price_note": "All prices are fictional INR, including foreign-region fixtures."}, indent=2))
    return nodes, edges


def read_rows(path):
    with Path(path).open(newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            out = {}
            for header, value in row.items():
                key, _, kind = header.partition(":")
                if not key or value == "": continue
                if kind == "float": value = float(value)
                elif kind == "int": value = int(value)
                elif kind.endswith("[]"):
                    value = [float(x) for x in value.split(";")] if kind == "float[]" else value.split(";")
                out[key] = value
            yield out


if __name__ == "__main__":
    import argparse
    p = argparse.ArgumentParser()
    p.add_argument("--root", default="data")
    p.add_argument("--agents", type=int, default=1200)
    args = p.parse_args()
    generate(args.root, args.agents)

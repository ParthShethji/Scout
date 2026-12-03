"""One graph contract, actual Neo4j in live mode; CSV adjacency for smoke tests."""
import json
from collections import defaultdict
from pathlib import Path
from .data import NODE_FIELDS, EDGE_FIELDS, read_rows


class CSVGraph:
    backend = "csv-adjacency-smoke"

    def __init__(self, root):
        self.root = Path(root)
        self.nodes = {label: {r["id"]: r for r in read_rows(self.root / "nodes" / f"{label}.csv")} for label in NODE_FIELDS}
        self.edges = {kind: list(read_rows(self.root / "relationships" / f"{kind}.csv")) for kind in EDGE_FIELDS}
        self.forward, self.reverse = defaultdict(list), defaultdict(list)
        for kind, rows in self.edges.items():
            for r in rows:
                self.forward[kind, r["start"]].append(r)
                self.reverse[kind, r["end"]].append(r)
        self.users = json.loads((self.root / "users.json").read_text())

    def all_nodes(self, label):
        return list(self.nodes[label].values())

    def category_of(self, pid):
        return self.forward["IN_CATEGORY", pid][0]["end"]

    def catalog(self):
        return [{**p, "category": self.category_of(p["id"]), "attributes": [e["end"] for e in self.forward["HAS_ATTRIBUTE", p["id"]]]} for p in self.all_nodes("Product")]

    def history(self, uid, category):
        if uid not in self.users: raise ValueError(f"Unknown user: {uid}")
        reviews, purchases, views, searches = [], [], [], []
        for e in self.forward["PURCHASED", uid]:
            if self.category_of(e["end"]) == category: purchases.append(e)
        for e in self.forward["VIEWED", uid]:
            if self.category_of(e["end"]) == category: views.append(e)
        for e in self.forward["WROTE", uid]:
            rid = e["end"]
            pid = self.forward["ABOUT", rid][0]["end"]
            if self.category_of(pid) != category: continue
            r = self.nodes["Review"][rid]
            for m in self.forward["MENTIONS", rid]:
                reviews.append({"review_id": rid, "product_id": pid, "rating": r["rating"], "attribute": m["end"], "sentiment": m["sentiment"], "confidence": m["confidence"], "text": r["text"]})
        for e in self.forward["SEARCHED", uid]:
            sid = e["end"]
            if self.forward["SEARCH_CATEGORY", sid][0]["end"] == category: searches.append(self.nodes["SearchEvent"][sid])
        categories = sorted({self.category_of(e["end"]) for e in self.forward["PURCHASED", uid] + self.forward["VIEWED", uid]})
        return {"reviews": reviews, "purchases": purchases, "views": views, "searches": searches, "categories": categories, "profile": self.users[uid]}

    def routes(self, product_ids, region=None):
        rows = []
        for pid in product_ids:
            for e in self.reverse["SELLS", pid]:
                aid = e["start"]
                regions = [x["end"] for x in self.forward["OPERATES_IN", aid]]
                if region and region not in regions: continue
                for v in self.reverse["SUPPLIED_BY", aid]:
                    # Ensure the vendor actually owns this offer, not just another agent's offer.
                    if v["start"] not in [x["end"] for x in self.forward["SOLD_BY", pid]]: continue
                    a = self.nodes["MarketplaceAgent"][aid]
                    rows.append({"product_id": pid, "agent_id": aid, "agent_name": a["name"], "vendor_id": v["start"], "region": region or regions[0], "reputation": a["reputation"], "policies": [self.nodes["Policy"][x["end"]]["terms"] for x in self.forward["HAS_POLICY", aid]]})
        return rows

    def store_embeddings(self, label, rows):
        for row in rows: self.nodes[label][row["id"]]["embedding"] = row["embedding"]

    def close(self):
        pass


HISTORY_REVIEWS = """
MATCH (u:User {id:$uid})-[:WROTE]->(r:Review)-[:ABOUT]->(p:Product)-[:IN_CATEGORY]->(:Category {id:$category})
MATCH (r)-[m:MENTIONS]->(a:Attribute)
RETURN r.id AS review_id, p.id AS product_id, r.rating AS rating, a.name AS attribute,
       m.sentiment AS sentiment, m.confidence AS confidence, r.text AS text
"""
ROUTES = """
UNWIND $ids AS pid
MATCH (p:Product {id:pid})<-[:SELLS]-(a:MarketplaceAgent)-[:OPERATES_IN]->(r:Region)
MATCH (v:Vendor)-[:SUPPLIED_BY]->(a)
MATCH (p)-[:SOLD_BY]->(v)
WHERE $region IS NULL OR r.id = $region
OPTIONAL MATCH (a)-[:HAS_POLICY]->(policy:Policy)
RETURN p.id AS product_id, a.id AS agent_id, a.name AS agent_name, v.id AS vendor_id,
       r.id AS region, a.reputation AS reputation, collect(DISTINCT policy.terms) AS policies
"""


class Neo4jGraph:
    backend = "neo4j"

    def __init__(self, root, uri="bolt://127.0.0.1:7687", auth=None):
        from neo4j import GraphDatabase
        self.root = Path(root)
        self.users = json.loads((self.root / "users.json").read_text())
        self.driver = GraphDatabase.driver(uri, auth=auth)
        self.driver.verify_connectivity()

    def query(self, cypher, **params):
        with self.driver.session(database="neo4j") as s:
            return [r.data() for r in s.run(cypher, **params)]

    def import_csv(self):
        # Labels/types come only from source-controlled schema, never LLM/user text.
        for label in NODE_FIELDS:
            self.query(f"CREATE CONSTRAINT id_{label} IF NOT EXISTS FOR (n:{label}) REQUIRE n.id IS UNIQUE")
            rows = list(read_rows(self.root / "nodes" / f"{label}.csv"))
            for start in range(0, len(rows), 500):
                self.query(f"UNWIND $rows AS row MERGE (n:{label} {{id:row.id}}) SET n += row", rows=rows[start:start+500])
        for kind, (sl, el, _) in EDGE_FIELDS.items():
            rows = list(read_rows(self.root / "relationships" / f"{kind}.csv"))
            payload = [{"start": r["start"], "end": r["end"], "props": {k: v for k, v in r.items() if k not in ("start", "end")}} for r in rows]
            for start in range(0, len(payload), 500):
                self.query(f"UNWIND $rows AS row MATCH (a:{sl} {{id:row.start}}), (b:{el} {{id:row.end}}) MERGE (a)-[e:{kind}]->(b) SET e += row.props", rows=payload[start:start+500])

    def all_nodes(self, label):
        if label not in NODE_FIELDS: raise ValueError("Invalid graph label")
        return [r["node"] for r in self.query(f"MATCH (n:{label}) RETURN properties(n) AS node ORDER BY n.id")]

    def catalog(self):
        rows = self.query("MATCH (p:Product)-[:IN_CATEGORY]->(c:Category) OPTIONAL MATCH (p)-[:HAS_ATTRIBUTE]->(a:Attribute) RETURN properties(p) AS p, c.id AS category, collect(a.name) AS attributes ORDER BY p.id")
        return [{**r["p"], "category": r["category"], "attributes": r["attributes"]} for r in rows]

    def history(self, uid, category):
        if uid not in self.users: raise ValueError(f"Unknown user: {uid}")
        kw = {"uid": uid, "category": category}
        reviews = self.query(HISTORY_REVIEWS, **kw)
        purchases = self.query("MATCH (:User {id:$uid})-[e:PURCHASED]->(p:Product)-[:IN_CATEGORY]->(:Category {id:$category}) RETURN e.price_paid AS price_paid, p.id AS end", **kw)
        views = self.query("MATCH (:User {id:$uid})-[e:VIEWED]->(p:Product)-[:IN_CATEGORY]->(:Category {id:$category}) RETURN p.id AS end, e.duration_seconds AS duration_seconds", **kw)
        searches = [x["s"] for x in self.query("MATCH (:User {id:$uid})-[:SEARCHED]->(s:SearchEvent)-[:SEARCH_CATEGORY]->(:Category {id:$category}) RETURN properties(s) AS s", **kw)]
        cats = self.query("MATCH (:User {id:$uid})-[:PURCHASED|VIEWED]->(:Product)-[:IN_CATEGORY]->(c:Category) RETURN DISTINCT c.id AS category", uid=uid)
        return {"reviews": reviews, "purchases": purchases, "views": views, "searches": searches, "categories": [r["category"] for r in cats], "profile": self.users[uid]}

    def routes(self, product_ids, region=None):
        return self.query(ROUTES, ids=product_ids, region=region)

    def store_embeddings(self, label, rows):
        if label not in NODE_FIELDS: raise ValueError("Invalid label")
        for start in range(0, len(rows), 300):
            self.query(f"UNWIND $rows AS row MATCH (n:{label} {{id:row.id}}) SET n.embedding=row.embedding", rows=rows[start:start+300])

    def close(self):
        self.driver.close()

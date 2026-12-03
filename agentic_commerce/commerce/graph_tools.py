"""Read-only, owner-scoped graph operations available to the model.

The agent does not generate Cypher. This layer translates typed operations into
parameterized Cypher (live) or equivalent adjacency traversals (smoke).
"""
import time
import hashlib
import json
from collections import defaultdict
import numpy as np
from .models import Clarification, Seed, UserContext
from .pipeline import build_context, merge_constraints, seed_query
from .search import satisfies


CONTEXT_TOOLS = {"lookup_taxonomy", "select_taxonomy", "get_user_context", "get_purchase_history", "get_user_preferences", "find_products_by_attributes", "get_decision_duration", "find_similar_users", "propose_seed"}
RETRIEVAL_TOOLS = {"find_marketplace_agents", "retrieve_products", "semantic_search", "hybrid_search", "expand_attributes"}


class GraphTools:
    def __init__(self, state, graph, index, taxonomy, budget=40):
        self.state, self.graph, self.index, self.taxonomy = state, graph, index, taxonomy
        self.base = getattr(graph, "base", graph)
        self.budget = budget

    def owner(self, uid):
        if uid != self.state.request.user_id: raise Clarification("User-history tools are restricted to the current shopper")
        if uid not in self.graph.users: raise Clarification("Unknown shopper ID")

    def call(self, name, **args):
        try: return self._call(name, **args)
        except Exception as e:
            self.state.record({"stage": "tool_error", "phase": self.state.phase, "tool": name,
                               "arguments": args, "error_type": type(e).__name__, "error": str(e)[:500]})
            raise

    def _call(self, name, **args):
        allowed = CONTEXT_TOOLS if self.state.phase == "investigate" else RETRIEVAL_TOOLS if self.state.phase == "retrieve" else set()
        if name not in allowed: raise Clarification(f"Tool {name} is unavailable in phase {self.state.phase}")
        if self.state.tool_calls >= self.budget: raise RuntimeError("Global tool-call budget exhausted")
        self.state.tool_calls += 1
        if name in RETRIEVAL_TOOLS and not self.state.seed_hash:
            raise Clarification("Gate A assessment must complete before marketplace tools become available")
        if self.state.seed_hash:
            self.check_locked()
        started = time.monotonic()
        self.state.record({"stage": "tool_start", "phase": self.state.phase, "tool": name, "arguments": args})
        try:
            result = getattr(self, name)(**args)
            event = {"stage": "tool", "phase": self.state.phase, "tool": name, "arguments": args, "observation": result, "duration_ms": round((time.monotonic() - started) * 1000)}
            self.state.record(event)
            return result
        except (ValueError, KeyError) as e:
            self.state.record({"stage": "tool", "phase": self.state.phase, "tool": name, "arguments": args, "error": str(e)})
            raise Clarification(str(e)) from e

    def check_locked(self):
        actual = hashlib.sha256(self.state.seed.model_dump_json().encode()).hexdigest()
        if actual != self.state.seed_hash: raise RuntimeError("Validated seed was modified")

    def lookup_taxonomy(self, query, parent_category=None, limit=8):
        return self.taxonomy.lookup(query, parent_category, min(limit, 12))

    def select_taxonomy(self, category_id):
        row = self.taxonomy.resolve(category_id)
        self.state.category_id = row["id"]
        self.state.context = None
        self.state.seed = None
        return row

    def get_user_context(self, user_id):
        self.owner(user_id)
        if not self.state.category_id:
            self.state.context = UserContext(user_id=user_id, default_region="IN")
            return self.state.context.model_dump()
        ctx = build_context(self.base, self.index, user_id, self.state.category_id, self.state.request.query)
        self.state.context = ctx
        return ctx.model_dump()

    def get_purchase_history(self, user_id, limit=20):
        self.owner(user_id)
        if hasattr(self.base, "query"):
            rows = self.base.query("MATCH (:User {id:$uid})-[e:PURCHASED]->(p:Product) RETURN p.id AS product_id, p.title AS title, e.price_paid AS price_paid, e.purchased_at AS purchased_at, e.decision_duration_seconds AS decision_duration_seconds ORDER BY purchased_at DESC, product_id LIMIT $limit", uid=user_id, limit=limit)
        else:
            rows = [{"product_id": e["end"], "title": self.index.by_id[e["end"]]["title"], **{k: e.get(k) for k in ["price_paid", "purchased_at", "decision_duration_seconds"]}} for e in self.base.forward["PURCHASED", user_id]]
            rows = sorted(rows, key=lambda r: (r["purchased_at"], r["product_id"]), reverse=True)[:limit]
        return rows

    def get_user_preferences(self, user_id):
        self.get_user_context(user_id)
        return [p.model_dump() for p in self.state.context.preferences]

    def get_decision_duration(self, user_id, product_id):
        self.owner(user_id)
        if hasattr(self.base, "query"):
            rows = self.base.query("MATCH (:User {id:$uid})-[e:PURCHASED]->(:Product {id:$pid}) RETURN e.decision_duration_seconds AS seconds", uid=user_id, pid=product_id)
            seconds = rows[0]["seconds"] if rows else None
        else:
            seconds = next((e.get("decision_duration_seconds") for e in self.base.forward["PURCHASED", user_id] if e["end"] == product_id), None)
        return {"product_id": product_id, "seconds": seconds, "known": seconds is not None}

    def find_products_by_attributes(self, attr_ids, min_sentiment=0.5, limit=50):
        if not self.state.category_id: raise Clarification("Select a taxonomy leaf first")
        canonical = [self.index.resolve(a, "attribute")[0] for a in attr_ids]
        history = self.base.history(self.state.request.user_id, self.state.category_id)
        evidence = defaultdict(set)
        for r in history["reviews"]:
            if r["sentiment"] >= min_sentiment:
                evidence[r["product_id"]].add(r["attribute"])
        ids = [pid for pid, attrs in evidence.items() if set(canonical).issubset(attrs)][:limit]
        return [self.product_summary(self.index.by_id[p]) for p in ids]

    def find_similar_users(self, user_id, top_k=10):
        self.owner(user_id)
        if hasattr(self.base, "query"):
            rows = self.base.query("MATCH (u:User)-[:PURCHASED]->(:Product)-[:HAS_ATTRIBUTE]->(a:Attribute) RETURN u.id AS user_id, collect(DISTINCT a.id) AS attributes")
            features = {r["user_id"]: set(r["attributes"]) for r in rows}
        else:
            features = defaultdict(set)
            for e in self.base.edges["PURCHASED"]:
                features[e["start"]].update(self.index.by_id[e["end"]]["attributes"])
        own = features.get(user_id, set())
        rows = [{"user_id": uid, "score": len(own & attrs) / max(1, len(own | attrs)), "method": "purchased_attribute_jaccard"} for uid, attrs in features.items() if uid != user_id and own & attrs]
        return sorted(rows, key=lambda r: (-r["score"], r["user_id"]))[:top_k]

    def propose_seed(self, preferred_attributes=None, search_text=None, infer_category=False):
        if self.state.request.category_id:
            self.select_taxonomy(self.state.request.category_id)
        elif infer_category:
            self.state.category_id = None
            self.state.context = None
        elif not self.state.category_id:
            raw = self.state.intent.raw_subcategory or self.state.intent.raw_category or self.state.request.query
            options = self.taxonomy.lookup(raw)
            if options and options[0]["match"] == "exact_or_alias":
                self.select_taxonomy(options[0]["id"])
        intent, request = self.state.intent, self.state.request
        if intent.intent_type != "product_search": raise Clarification("No product-search intent available")
        if intent.confidence < 0.5: self.state.warn("Low parser confidence; continuing with the parsed requirements")
        for issue in intent.unresolved: self.state.warn("Unresolved requirement: " + issue)
        row = self.taxonomy.resolve(self.state.category_id) if self.state.category_id else {"category": None, "subcategory": None, "id": None}
        profile = self.graph.users[request.user_id]
        ctx = self.state.context or UserContext(user_id=request.user_id, default_region=profile.get("default_region"))
        self.state.context = ctx
        attrs, sources = [], {}
        for raw in intent.raw_attributes + request.required_attributes:
            try: name, source = self.index.resolve(raw, "attribute")
            except Clarification:
                name, source = raw.strip(), "unresolved_requested_attribute"
                self.state.warn(f"Attribute {raw!r} has no canonical match; retained as an unmet feature")
            attrs.append(name); sources[name] = source
        # Known exact category/leaf in the parsed request cannot be swapped by the planner.
        raw = intent.raw_subcategory or intent.raw_category
        try: explicit = self.taxonomy.resolve(raw, intent.raw_category if intent.raw_category in self.taxonomy.tree and intent.raw_subcategory else None)
        except Clarification:
            explicit = None
            if not request.category_id:
                self.state.warn(f"Category interpretation is provisional: {row['id'] or 'inferred semantic search'}")
        if self.state.request.category_id and explicit and explicit["id"] != row["id"]:
            raise Clarification("Explicit category conflicts with request category")
        if not infer_category and not self.state.request.category_id and explicit and explicit["id"] != row["id"]:
            self.state.warn("Corrected planner category to the explicit product category")
            row = explicit
            self.state.category_id = row["id"]
            ctx = UserContext(user_id=request.user_id, default_region=profile.get("default_region"))
            self.state.context = ctx
        constraints, cp = merge_constraints(intent.raw_filters, request.filters, ctx.default_region)
        available = {p.attribute: p for p in ctx.preferences if p.weight > 0}
        prefs = list(available)[:4] if preferred_attributes is None else preferred_attributes
        unsupported = sorted(set(prefs) - set(available))
        if unsupported: self.state.warn("Ignored preferences without history evidence: " + ", ".join(unsupported))
        prefs = [a for a in prefs if a in available]
        source = "curated_taxonomy" if row["id"] else "model_inference"
        seed = Seed(allow_attribute_mismatch=True, category=row["category"], subcategory=row["subcategory"], search_text=search_text or request.query, attributes=sorted(set(attrs)), preferred_attributes=prefs, filters=constraints, provenance={"category": source, "subcategory": source, "category_id": row["id"], "search_text": "model_inference" if search_text else "user_query", "attributes": sources, "filters": cp, "preferred_attributes": {a: available[a].evidence for a in prefs}, "embedding": self.index.encoder.name})
        seed.embedding = self.index.encoder.encode([seed_query(seed)])[0].tolist()
        self.state.seed = seed
        return seed.model_dump(exclude={"embedding"})

    def eligible(self):
        if not self.state.seed_hash: raise Clarification("Gate A assessment must complete before marketplace retrieval")
        self.check_locked()
        return [p for p in self.index.products if satisfies(p, self.state.seed)]

    def find_marketplace_agents(self, category=None, region=None, attributes=None, price_range=None, limit=20):
        seed = self.state.seed
        if category and category not in (seed.category, seed.subcategory, self.state.category_id): raise Clarification("Cannot replace the validated category")
        if region and region != seed.filters.region: raise Clarification("Cannot replace the validated region")
        products = self.eligible()
        query = self.index.encoder.encode([seed.search_text or self.state.request.query])[0]
        relevance = {p['id']: float(self.index.vectors[self.index.position[p['id']]] @ query) for p in products}
        if price_range:
            lo, hi = price_range
            if (lo, hi) != (seed.filters.min_price, seed.filters.max_price):
                raise Clarification("Price ranges must come from explicit filters, not tool guesses")
        routes = self.graph.routes([p["id"] for p in products], seed.filters.region)
        agents = {}
        for r in routes:
            a = agents.setdefault(r["agent_id"], {"id": r["agent_id"], "name": r["agent_name"], "region": r["region"], "reputation": r["reputation"], "matching_offers": 0, "semantic_score": -1.0})
            a["matching_offers"] += 1
            a["semantic_score"] = max(a["semantic_score"], relevance[r['product_id']])
        result = sorted(agents.values(), key=lambda a: (-a["semantic_score"], -a["reputation"], a["id"]))[:limit]
        self.state.discovered_agents = sorted(set(self.state.discovered_agents) | {a["id"] for a in result})
        return result

    @staticmethod
    def product_summary(p):
        if hasattr(p, "model_dump"): p = p.model_dump()
        return {k: p[k] for k in ["id", "product_id", "agent_id", "title", "price", "category", "subcategory", "attributes"] if k in p}

    def remember(self, results):
        for c in results: self.state.candidates[f"{c.product_id}@{c.agent_id}"] = c
        if not results: self.state.empty_search_observed = True
        return {"count": len(results), "items": [self.product_summary(c) for c in results[:8]], "stored_candidates": len(self.state.candidates), "note": "Only the first eight observations are shown; all returned candidates are stored for Gate B."}

    def retrieve_products(self, agent_ids, top_k=50):
        if not set(agent_ids).issubset(self.state.discovered_agents): raise Clarification("Use agent IDs returned by find_marketplace_agents")
        # Filter agents BEFORE truncating, so agents with lower global rank remain retrievable.
        all_rows = self.index.retrieve(self.state.seed, seed_query(self.state.seed), pool_size=max(1, len(self.index.products) * 2))
        return self.remember([c for c in all_rows if c.agent_id in agent_ids][:top_k])

    def hybrid_search(self, query, top_k=50):
        self.eligible()
        return self.remember(self.index.retrieve(self.state.seed, query, pool_size=top_k, strategy="hybrid"))

    def semantic_search(self, query, top_k=50):
        self.eligible()
        return self.remember(self.index.retrieve(self.state.seed, query, pool_size=top_k))

    def expand_attributes(self, product_ids):
        seen = {c.product_id for c in self.state.candidates.values()}
        if not set(product_ids) <= seen: raise Clarification("Inspect only products returned by discovery tools")
        if hasattr(self.base, "query"):
            rows = self.base.query("UNWIND $ids AS pid MATCH (p:Product {id:pid})-[h:HAS_ATTRIBUTE]->(a:Attribute) RETURN p.id AS id, collect({id:a.id,name:a.name,weight:h.weight}) AS attributes", ids=product_ids)
            return {r["id"]: r["attributes"] for r in rows}
        return {pid: [{"id": e["end"], "name": e["end"], "weight": e["weight"]} for e in self.base.forward["HAS_ATTRIBUTE", pid]] for pid in product_ids}

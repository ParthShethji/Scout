"""Exact vector index + BM25; hard-filter BEFORE ranking, then bounded graph traversal."""
import re
import hashlib
import json
from collections import defaultdict
from pathlib import Path
import numpy as np
from .models import Candidate


def tokens(text):
    return re.findall(r"[a-z0-9]+", text.lower())


def product_text(p):
    return f"{p['title']}. {p['category']} {p['subcategory']}. {' '.join(p['attributes'])}. {p['description']}"


class SemanticEncoder:
    name = "sentence-transformers/all-MiniLM-L6-v2"
    semantic = True

    def __init__(self, device="cpu"):
        from sentence_transformers import SentenceTransformer
        self.model = SentenceTransformer(self.name, device=device)

    def encode(self, texts):
        return self.model.encode(texts, normalize_embeddings=True, convert_to_numpy=True, show_progress_bar=False).astype("float32")


class SmokeEncoder:
    """Lexical test double. NEVER described as semantic retrieval."""
    name = "smoke-hashed-token-v1"
    semantic = False

    def encode(self, texts):
        out = np.zeros((len(texts), 384), dtype="float32")
        for i, text in enumerate(texts):
            for token in tokens(text):
                n = int(hashlib.sha256(token.encode()).hexdigest()[:8], 16) % 384
                out[i, n] += 1
        return out / np.maximum(np.linalg.norm(out, axis=1, keepdims=True), 1e-12)


class Reranker:
    def __init__(self, device="cpu"):
        import torch
        from sentence_transformers import CrossEncoder
        self.model = CrossEncoder("cross-encoder/ms-marco-MiniLM-L6-v2", device=device, activation_fn=torch.nn.Sigmoid())

    def score(self, query, docs):
        if not docs: return []
        return np.asarray(self.model.predict([(query, d) for d in docs], batch_size=16)).reshape(-1).tolist()


class SmokeReranker:
    def score(self, query, docs):
        q = set(tokens(query))
        return [len(q & set(tokens(d))) / max(1, len(q)) for d in docs]


def satisfies(p, seed):
    c = seed.filters
    if seed.category and p["category"] != seed.category: return False
    if seed.subcategory and p["subcategory"].casefold() != seed.subcategory.casefold(): return False
    if not seed.allow_attribute_mismatch and not set(seed.attributes).issubset(p["attributes"]): return False
    if p["stock"] <= 0: return False
    if c.min_price is not None and p["price"] < c.min_price: return False
    if c.max_price is not None and p["price"] > c.max_price: return False
    for field in ["brand", "model", "condition", "color"]:
        value = getattr(c, field)
        if value is not None and str(p[field]).casefold() != value.casefold(): return False
    if c.product_family and not re.search(r"\b" + re.escape(c.product_family) + r"(?:\b|\d)", p["model"], re.I): return False
    if p["brand"].casefold() in [s.casefold() for s in c.excluded_brands]: return False
    return True


class SearchIndex:
    def __init__(self, graph, encoder, cache_dir=None):
        from rank_bm25 import BM25Okapi
        self.graph, self.encoder = graph, encoder
        self.products = graph.catalog()
        self.by_id = {p["id"]: p for p in self.products}
        self.position = {p["id"]: i for i, p in enumerate(self.products)}
        self.structured = defaultdict(set)
        for i, p in enumerate(self.products):
            for field in ["category", "subcategory", "brand", "model", "condition", "color", "currency"]:
                self.structured[field, str(p[field]).casefold()].add(i)
            for attribute in p["attributes"]:
                self.structured["attribute", attribute].add(i)
        self.documents = [product_text(p) for p in self.products]
        self.bm25 = BM25Okapi([tokens(d) or ["empty"] for d in self.documents]) if self.documents else None
        self.attributes = graph.all_nodes("Attribute")
        self.categories = graph.all_nodes("Category")
        self.vectors = self._cached_encode(self.documents, cache_dir)
        self.attribute_vectors = encoder.encode([a["name"] + " " + " ".join(a.get("aliases", [])) for a in self.attributes])
        self.category_vectors = encoder.encode([c["name"] + " " + " ".join(c.get("aliases", [])) for c in self.categories])

    def _cached_encode(self, docs, cache_dir):
        if not cache_dir: return self.encoder.encode(docs)
        cache = Path(cache_dir)
        cache.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256(json.dumps([self.encoder.name, docs]).encode()).hexdigest()
        path = cache / f"products-{digest}.npy"
        if path.exists(): return np.load(path, allow_pickle=False)
        v = self.encoder.encode(docs)
        np.save(path, v)
        return v

    def persist_embeddings(self, output_data=None):
        from .data import NODE_FIELDS, write_csv
        pairs = [("Product", self.products, self.vectors), ("Attribute", self.attributes, self.attribute_vectors), ("Category", self.categories, self.category_vectors)]
        for label, field in [("Review", "text"), ("SearchEvent", "query")]:
            rows = self.graph.all_nodes(label)
            if rows: pairs.append((label, rows, self.encoder.encode([r[field] for r in rows])))
        for label, rows, vectors in pairs:
            payload = [{"id": r["id"], "embedding": v.tolist()} for r, v in zip(rows, vectors)]
            self.graph.store_embeddings(label, payload)
            if output_data:
                export = [{**r, "embedding": v.tolist(), "": label} for r, v in zip(rows, vectors)]
                write_csv(Path(output_data) / "nodes" / f"{label}.csv", NODE_FIELDS[label] + [":LABEL"], export)

    def resolve(self, raw, label, history=()):
        rows = self.categories if label == "category" else self.attributes
        vec = self.category_vectors if label == "category" else self.attribute_vectors
        raw = (raw or "").strip().casefold()
        for r in rows:
            if raw == r["name"].casefold(): return r["name"], "user_history" if r["name"] in history else "graph_canonical"
        for r in rows:
            if raw in [a.casefold() for a in r.get("aliases", [])]: return r["name"], "graph_alias"
        # Conservative threshold plus ambiguity margin; lexical smoke never fabricates a semantic match.
        if raw and self.encoder.semantic and len(rows):
            scores = vec @ self.encoder.encode([raw])[0]
            order = np.argsort(-scores)
            if scores[order[0]] >= 0.85 and (len(order) < 2 or scores[order[0]] - scores[order[1]] >= 0.08):
                return rows[order[0]]["name"], "graph_embedding"
        from .models import Clarification
        raise Clarification(f"Cannot resolve {label} {raw!r} to the catalog. Please clarify.")

    def attribute_search(self, text, k=5):
        scores = self.attribute_vectors @ self.encoder.encode([text])[0]
        return [{"attribute": self.attributes[i]["name"], "similarity": float(scores[i])} for i in np.argsort(-scores)[:k]]

    def retrieve(self, seed, query, pool_size=30, strategy="semantic"):
        # Exact filtering before scoring avoids ANN post-filter starvation.
        eligible = set(self.structured["category", seed.category.casefold()]) if seed.category else set(range(len(self.products)))
        for attribute in ([] if seed.allow_attribute_mismatch else seed.attributes):
            eligible &= self.structured["attribute", attribute]
        for field in ["brand", "model", "condition", "color"]:
            value = getattr(seed.filters, field)
            if value is not None: eligible &= self.structured[field, value.casefold()]
        allowed = np.array([i for i in sorted(eligible) if satisfies(self.products[i], seed)], dtype=int)
        if not len(allowed): return []
        semantic = self.vectors[allowed] @ self.encoder.encode([query])[0]
        lexical = self.bm25.get_scores(tokens(query))[allowed]
        sem_order, lex_order = np.argsort(-semantic), np.argsort(-lexical)
        rrf = np.zeros(len(allowed))
        for order, weight in [(sem_order, 1.0), (lex_order, 2.0 if strategy == "lexical" else 1.0)]:
            for rank, i in enumerate(order): rrf[i] += weight / (60 + rank + 1)
        # Use the attribute index's canonical IDs for an inverted attribute eligibility check above.
        ranked = sorted(range(len(allowed)), key=lambda i: (-float(semantic[i]) if strategy == "semantic" else -rrf[i], -len(set(seed.attributes) & set(self.products[allowed[i]]["attributes"])), self.products[allowed[i]]["id"]))
        # Routes are intersected BEFORE truncation: region-mismatched agents cannot starve valid offers.
        ordered_pids = [self.products[allowed[i]]["id"] for i in ranked]
        routes = self.graph.routes(ordered_pids, seed.filters.region)
        route_by_pid = {}
        for r in routes:
            route_by_pid.setdefault(r["product_id"], []).append(r)
        out = []
        for i in ranked:
            p = self.products[allowed[i]]
            for route in route_by_pid.get(p["id"], []):
                attrs = {k: p[k] for k in ["title", "description", "category", "subcategory", "attributes", "brand", "model", "condition", "color", "currency", "price", "stock"]}
                out.append(Candidate(**attrs, **route, retrieval_score=float(semantic[i] if strategy == "semantic" else rrf[i])))
            if len(out) >= pool_size: break
        return out[:pool_size]

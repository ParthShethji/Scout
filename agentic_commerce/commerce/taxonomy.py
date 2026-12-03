"""Curated taxonomy. Leaf IDs are namespaced; 'storage' alone is ambiguous."""
from typing import Final
import json
from pathlib import Path
import numpy as np
from .models import Clarification

TAXONOMY: Final[dict[str, list[str]]] = {
    "electronics": ["headphones", "earbuds", "speakers", "smartphones", "laptops", "tablets", "smartwatches", "cameras"],
    "computing": ["monitors", "keyboards", "mice", "printers", "storage", "networking", "webcams"],
    "home_appliances": ["refrigerators", "washing_machines", "microwaves", "air_conditioners", "vacuum_cleaners", "water_purifiers"],
    "kitchen": ["cookware", "knives", "blenders", "coffee_makers", "mixers", "toasters"],
    "fashion": ["shirts", "t_shirts", "jeans", "trousers", "jackets", "shoes", "sandals", "wallets", "belts"],
    "beauty": ["skincare", "haircare", "fragrances", "makeup", "grooming"],
    "sports": ["fitness_equipment", "sportswear", "footwear", "outdoor_gear", "cycling"],
    "books": ["fiction", "non_fiction", "academic", "comics", "children"],
    "gaming": ["consoles", "controllers", "games", "gaming_headsets", "gaming_chairs"],
    "furniture": ["sofas", "beds", "tables", "chairs", "storage", "lighting"],
}
from .catalog_expansion import expanded_categories
TAXONOMY.update(expanded_categories())
VALID_CATEGORIES: Final[frozenset[str]] = frozenset(TAXONOMY)
ALIASES = {"phones": "electronics/smartphones", "phone": "electronics/smartphones", "iphone": "electronics/smartphones", "smartphone": "electronics/smartphones", "headphone": "electronics/headphones", "laptop": "electronics/laptops", "camera": "electronics/cameras"}


class Taxonomy:
    def __init__(self, encoder, source=None):
        self.tree = json.loads(Path(source).read_text()) if source else TAXONOMY
        if not isinstance(self.tree, dict) or not self.tree:
            raise ValueError("Taxonomy must be a nonempty object")
        self.leaves = {}
        for parent, children in self.tree.items():
            if not isinstance(children, list) or not all(isinstance(c, str) and c for c in children):
                raise ValueError("Each taxonomy parent must contain leaf names")
            if len(children) != len(set(children)): raise ValueError("Duplicate leaf within parent")
            for child in children:
                self.leaves[f"{parent}/{child}"] = {"id": f"{parent}/{child}", "category": parent, "subcategory": child}
        self.ids = sorted(self.leaves)
        self.encoder = encoder
        self.vectors = encoder.encode([x.replace("/", " ").replace("_", " ") for x in self.ids])

    def resolve(self, value, parent=None):
        value = (value or "").strip().lower().replace(" ", "_")
        if value in ALIASES: value = ALIASES[value]
        if value in self.leaves:
            row = self.leaves[value]
            if parent and row["category"] != parent: raise Clarification("Taxonomy parent conflicts with leaf")
            return row
        found = [v for v in self.leaves.values() if v["subcategory"] == value and (not parent or v["category"] == parent)]
        if len(found) == 1: return found[0]
        if len(found) > 1: raise Clarification(f"Ambiguous subcategory {value}: choose a parent category")
        raise Clarification(f"No exact taxonomy leaf for {value!r}; use lookup_taxonomy or clarify")

    def lookup(self, query, parent=None, limit=8):
        try:
            exact = self.resolve(query, parent)
            return [{**exact, "match": "exact_or_alias", "similarity": 1.0}]
        except Clarification: pass
        q = query.lower().replace(" ", "_")
        duplicates = [v for v in self.leaves.values() if v["subcategory"] == q and (not parent or v["category"] == parent)]
        if duplicates: return [{**r, "match": "ambiguous_exact", "similarity": 1.0} for r in duplicates]
        scores = self.vectors @ self.encoder.encode([query])[0]
        return [{**self.leaves[self.ids[i]], "match": "semantic_candidate" if self.encoder.semantic else "lexical_test_candidate", "similarity": float(scores[i])} for i in np.argsort(-scores) if not parent or self.leaves[self.ids[i]]["category"] == parent][:limit]


class HierarchicalGraph:
    """Expose top-level category + leaf while retaining composite IDs in Neo4j."""
    def __init__(self, graph):
        self.base = graph

    def __getattr__(self, name): return getattr(self.base, name)

    def catalog(self):
        rows = self.base.catalog()
        for p in rows:
            path = p["category"]
            if "/" in path:
                p["category"], p["subcategory"] = path.split("/", 1)
            p["category_id"] = path
        return rows

"""Bridge graph reasoning to the authoritative marketplace catalog.

Only public listing fields and non-financial request constraints enter the graph
runtime. Buyer caps and seller floors remain in marketplace policy checks.
"""
from __future__ import annotations

import asyncio
import os
import re
import json
from decimal import Decimal
from functools import partial
from pathlib import Path

from pydantic import Field, model_validator
from commerce.models import Filters, Intent, Request, UserContext, Seed, GateA
from commerce.graph_tools import GraphTools
from commerce.llm import SmokeParser, SmokeJudge
from commerce.pipeline import merge_constraints
from commerce.react_agent import ReActUserAgent
from commerce.react_controller import ScriptedController
from commerce.search import SearchIndex, SmokeEncoder, SmokeReranker
from commerce.taxonomy import Taxonomy
from marketplace.discovery import diverse
from marketplace.models import NeedInput
from marketplace.providers import parser_input


from marketplace.category_registry import CATEGORIES, REVERSE_CATEGORIES, graph_category


class GraphNeedInput(NeedInput):
    features: list[str] = Field(default_factory=list, max_length=12)
    product_filters: Filters = Field(default_factory=Filters)

    @model_validator(mode='before')
    @classmethod
    def legacy_filters(cls, value):
        if not isinstance(value, dict): return value
        value = dict(value)
        if 'product_constraints' in value:
            old = value.pop('product_constraints')
            if 'product_filters' in value and Filters.model_validate(old) != Filters.model_validate(value['product_filters']):
                raise ValueError('Conflicting product_filters and product_constraints')
            value['product_filters'] = old
        return value

    @property
    def product_constraints(self): return self.product_filters


class CatalogRequest(Request):
    # Marketplace RFQs accept up to 30 invitations. Standalone notebook requests
    # retain their original ten-result limit.
    top_k: int = Field(default=30, ge=1, le=30)


def to_paise(rupees):
    value = Decimal(str(rupees)) * 100
    if not value.is_finite() or value < 0 or value != value.to_integral_value():
        raise ValueError('Amount must be nonnegative INR with at most two decimal places')
    return int(value)


def attributes_to_features(attributes):
    # Explicit schema conversion; never infer a feature from seller prose.
    features = []
    for key, value in sorted(attributes.items()):
        if key in {'brand', 'model', 'condition', 'color', 'product_family'}:
            continue
        if str(value).casefold() in {'true', 'yes'}:
            features.append(key.replace('_', ' '))
        elif str(value).casefold() not in {'false', 'no'}:
            features.append(f'{key.replace("_", " ")}: {value}')
    return features


class FixedParser:
    def __init__(self, intent): self.intent = intent
    async def parse(self, query, feedback=None): return self.intent.model_copy(deep=True)


class MarketplaceSmokeParser(SmokeParser):
    async def parse(self, query, feedback=None):
        intent = await super().parse(query, feedback)
        if intent.raw_category is None and re.search(r'\btablets?\b', query, re.I):
            intent.raw_category = 'electronics/tablets'
            intent.confidence = .9
        # The upstream smoke parser handles exclusions and iPhone but omits
        # positive standalone brands. Preserve them as explicit constraints.
        for brand in ('Apple', 'Sony', 'Bose', 'Samsung', 'Google', 'Lenovo'):
            if re.search(r'\b' + brand + r'\b', query, re.I) and brand not in intent.raw_constraints.excluded_brands:
                intent.raw_constraints.brand = brand
        return intent


class PublicCatalog:
    """Per-request inventory snapshot; graph product IDs equal listing IDs."""
    def __init__(self, rows, buyer_id, category):
        self.users = {buyer_id: {'default_region': 'IN'}}
        self.rows = {r['listing_id']: r for r in rows}
        self.products = []
        for r in rows:
            actual = graph_category(r['category'])
            parent, leaf = actual.split('/', 1)
            a = r['attributes']
            self.products.append(dict(id=r['listing_id'], title=r['title'], description='',
                category=parent, subcategory=leaf, attributes=attributes_to_features(a),
                brand=a.get('brand', ''), model=a.get('model', ''),
                condition=a.get('condition', ''), color=a.get('color', ''),
                currency='INR', price=float(Decimal(r['price']) / 100), stock=r['stock']))

    def catalog(self): return self.products

    def all_nodes(self, label):
        if label == 'Category':
            return [{'id': k, 'name': k, 'aliases': []} for k in CATEGORIES]
        if label == 'Attribute':
            names = sorted({a for p in self.products for a in p['attributes']})
            return [{'id': a, 'name': a, 'aliases': []} for a in names]
        return []

    def routes(self, product_ids, region=None):
        if region not in (None, 'IN'): return []
        return [dict(product_id=pid, agent_id=self.rows[pid]['agent_id'],
            agent_name=self.rows[pid]['agent_id'], vendor_id=self.rows[pid]['owner_id'],
            region='IN', reputation=self.rows[pid]['features']['reputation'], policies=[])
            for pid in product_ids if pid in self.rows]


class MemoryTools(GraphTools):
    """Keep history separate from the current purchasable catalog."""
    def __init__(self, *args, memory, **kwargs):
        super().__init__(*args, **kwargs)
        self.memory = memory

    def get_user_context(self, user_id):
        self.owner(user_id)
        if not self.state.category_id:
            self.state.context = UserContext(user_id=user_id, default_region='IN')
            return self.state.context.model_dump()
        context = self.memory.context(user_id, self.state.category_id, self.state.request.query)
        if context.user_id != user_id: raise ValueError('History owner mismatch')
        self.state.context = context
        return context.model_dump()

    def get_purchase_history(self, user_id, limit=20):
        self.owner(user_id)
        return self.memory.purchases(user_id)[:limit]

    def find_products_by_attributes(self, attr_ids, min_sentiment=0.5, limit=50):
        # Context exposes evidence-backed preferences; unverified history products
        # must never become purchasable candidates.
        return []

    def find_similar_users(self, user_id, top_k=10):
        self.owner(user_id)
        return []

    def get_decision_duration(self, user_id, product_id):
        self.owner(user_id)
        return {'product_id': product_id, 'seconds': None, 'known': False}

    def expand_attributes(self, product_ids):
        seen = {c.product_id for c in self.state.candidates.values()}
        if not set(product_ids) <= seen: raise ValueError('Inspect retrieved products only')
        return {pid: [{'id': a, 'name': a, 'weight': 1.0}
                      for a in self.index.by_id[pid]['attributes']] for pid in product_ids}


class GraphDiscovery:
    def __init__(self, memory, mode='smoke', parser=None, controller=None, judge=None,
                 encoder=None, reranker=None):
        if mode not in {'smoke', 'live'}: raise ValueError('Unknown graph mode')
        self.memory, self.mode = memory, mode
        if mode == 'live':
            from commerce.llm import OllamaParser, CLMJudge
            from commerce.react_controller import ReActController
            from commerce.search import SemanticEncoder, Reranker
            self.parser = parser or OllamaParser()
            self.controller = controller or ReActController()
            self.judge = judge or CLMJudge()
            self.encoder = encoder or SemanticEncoder('cpu')
            self.reranker = reranker or Reranker('cpu')
        else:
            self.parser = parser or MarketplaceSmokeParser()
            self.controller = controller or ScriptedController()
            self.judge = judge or SmokeJudge()
            self.encoder = encoder or SmokeEncoder()
            self.reranker = reranker or SmokeReranker()
        self.taxonomy = Taxonomy(self.encoder)
        # Marketplace-only legacy categories remain available without changing
        # the standalone taxonomy's precisely 1,000-leaf expansion.
        for cid in CATEGORIES:
            if cid not in self.taxonomy.leaves:
                parent, leaf = cid.split('/')
                self.taxonomy.leaves[cid] = dict(id=cid, category=parent, subcategory=leaf)
        self.taxonomy.ids = sorted(self.taxonomy.leaves)
        self.taxonomy.vectors = self.encoder.encode([x.replace('/', ' ').replace('_', ' ') for x in self.taxonomy.ids])

    def prepare(self, data: GraphNeedInput):
        # The same privacy guard applies even when category is structured.
        query = parser_input(data.text)
        intent = asyncio.run(self.parser.parse(query, []))
        if intent.intent_type != 'product_search': raise ValueError('Not a product search')
        if intent.raw_filters.min_price is not None or intent.raw_filters.max_price is not None:
            raise ValueError('Parser returned a financial constraint; use structured limits')
        filters, _ = merge_constraints(intent.raw_filters, data.product_filters, 'IN')
        base = data.model_dump(exclude={'features', 'product_filters'})
        if filters.max_price is not None:
            base['limits']['max_amount'] = min(base['limits']['max_amount'], to_paise(filters.max_price))
        minimum = to_paise(filters.min_price) if filters.min_price is not None else 0
        maximum = to_paise(filters.max_price) if filters.max_price is not None else None
        if minimum > base['limits']['max_amount']: raise ValueError('Minimum price exceeds spending limit')
        public_filters = filters.model_copy(update={'min_price': None, 'max_price': None})
        # Explicit hard scalar fields participate in the shared seed contract too.
        hard = {k: v for k, v in data.hard_attributes.items() if k in ('brand', 'model', 'condition', 'color', 'product_family')}
        public_filters, _ = merge_constraints(public_filters, Filters(**hard), 'IN')
        structured_public, _ = merge_constraints(data.product_filters.model_copy(update={'min_price': None, 'max_price': None}), Filters(**hard), 'IN')
        base['hard_attributes'].pop('product_family', None)  # enforced against the actual model by backend policy
        intent = intent.model_copy(update={'raw_filters': public_filters})
        category = None
        if data.category_path:
            if data.category_path not in REVERSE_CATEGORIES: raise ValueError('Category has no marketplace mapping')
            category = REVERSE_CATEGORIES[data.category_path]
        features = list(dict.fromkeys(data.features + attributes_to_features(data.attributes)))
        graph = PublicCatalog([], data.buyer_id, category)
        runtime = ReActUserAgent(graph, SearchIndex(graph, self.encoder), FixedParser(intent), self.judge,
            self.reranker, self.taxonomy, self.controller, self.mode,
            tools_factory=partial(MemoryTools, memory=self.memory))
        request = CatalogRequest(user_id=data.buyer_id, query=query, category_id=category,
            filters=structured_public, required_attributes=features)
        outcome = asyncio.run(runtime.run(request, prepare_only=True))
        if outcome.seed is None or outcome.status == 'validation_failed':
            raise ValueError('Seed preparation failed: ' + outcome.message)
        prepared = outcome.seed
        category = prepared.provenance.get('category_id')
        base['category_path'] = CATEGORIES[category] if category else None
        for field in ('brand', 'model', 'condition', 'color'):
            value = getattr(prepared.filters, field)
            if value is not None: base['hard_attributes'][field] = value
        if any(base['hard_attributes'].get('brand', '').casefold() == b.casefold()
               for b in prepared.filters.excluded_brands): raise ValueError('Requested brand is excluded')
        meta = dict(version=2, category=category, intent=intent.model_dump(), seed=prepared.model_dump(),
                    gate_a=runtime.last_state.gate_a.model_dump(), preparation_trace=outcome.trace,
                    preparation_warnings=outcome.warnings, features=features, minimum_amount=minimum,
                    maximum_amount=maximum, product_family=prepared.filters.product_family,
                    excluded_brands=prepared.filters.excluded_brands)
        return NeedInput(**base), meta

    def run(self, need, parsed, profile, pool):
        meta = parsed['user_graph']
        if not pool['rfq_candidates']:
            return {**pool, 'status': 'no_match', 'mode': self.mode,
                    'trace': meta.get('preparation_trace', []), 'warnings': meta.get('preparation_warnings', []),
                    'selection_version': 2, 'search_scope': meta.get('category')}
        graph = PublicCatalog(pool['rfq_candidates'], need['buyer_id'], meta['category'])
        index = SearchIndex(graph, self.encoder)
        intent = Intent.model_validate(meta['intent'])
        runtime = ReActUserAgent(graph, index, FixedParser(intent), self.judge, self.reranker,
            self.taxonomy, self.controller, self.mode,
            tools_factory=partial(MemoryTools, memory=self.memory))
        request = CatalogRequest(user_id=need['buyer_id'], query=need['text'],
            filters=intent.raw_filters, required_attributes=meta['features'])
        prepared_seed = Seed.model_validate(meta['seed']) if meta.get('seed') else None
        prepared_gate = GateA.model_validate(meta['gate_a']) if meta.get('gate_a') else None
        outcome = asyncio.run(runtime.run(request, prepared_seed=prepared_seed, prepared_gate=prepared_gate))
        public = {r['listing_id']: r for r in pool['rfq_candidates']}
        rows = []
        for candidate in outcome.results:
            row = public[candidate.product_id].copy()
            row['match'] = candidate.model_dump(include={'confidence', 'confidence_label',
                'missing_attributes', 'warnings', 'score_components'})
            row['rank_score'] = round(.5 * row['score'] + .5 * candidate.confidence, 6)
            rows.append(row)
        rows.sort(key=lambda r: (-r['rank_score'], r['listing_id']))
        # Graph ordering incorporates personal relevance; existing owner diversity
        # and new-active-seller exploration still apply to the displayed shortlist.
        return dict(shortlist=diverse([r for r in rows if r['affordability'] != 'quote_required']),
            rfq_candidates=rows, relaxations=pool['relaxations'], eligible_count=pool['eligible_count'],
            status=outcome.status, mode=self.mode, warnings=list(dict.fromkeys(meta.get('preparation_warnings', []) + outcome.warnings)), trace=meta.get('preparation_trace', []) + outcome.trace,
            selection_version=2, search_scope=meta.get('category'),
            embedding_mode=self.encoder.name)


def configured_graph(db):
    from marketplace.user_memory import EventMemory, Neo4jMemory
    uri = os.environ.get('USER_GRAPH_NEO4J_URI')
    bindings_path = os.environ.get('USER_GRAPH_BINDINGS')
    bindings = json.loads(Path(bindings_path).read_text()) if bindings_path else {}
    memory = Neo4jMemory(uri, os.environ.get('USER_GRAPH_NEO4J_USER', 'neo4j'),
                         os.environ['USER_GRAPH_NEO4J_PASSWORD'], bindings=bindings) if uri else EventMemory(db)
    return GraphDiscovery(memory, mode=os.environ.get('USER_GRAPH_MODE', 'smoke'))

"""No database or model service required."""
import json
from datetime import datetime, timedelta, timezone
import pytest
from marketplace.user_graph import GraphDiscovery, GraphNeedInput, PublicCatalog
from marketplace.category_registry import CATEGORIES
from marketplace.expanded_seed import generate, seed_expanded
from marketplace.discovery import discover
from commerce.models import UserContext


class Memory:
    def context(self, buyer, category, query): return UserContext(user_id=buyer)
    def purchases(self, buyer): return []


def request(**kw):
    return GraphNeedInput(text=kw.pop('text', 'silicone pans for baking cakes'), limits=dict(max_amount=1234567,
        allowed_rails=['razorpay'], expires_at=datetime.now(timezone.utc) + timedelta(hours=1)), **kw)


def test_category_free_preparation_privacy_and_filters():
    graph = GraphDiscovery(Memory())
    data, meta = graph.prepare(request(product_filters={'color': 'white'}))
    assert data.category_path is None and meta['seed']['category'] is None
    assert data.hard_attributes['color'] == 'white'
    assert meta['version'] == 2
    model_context = json.dumps([meta['seed'], meta['preparation_trace']])
    assert '1234567' not in model_context and 'max_amount' not in model_context
    assert meta['seed']['filters']['max_price'] is None
    assert len(CATEGORIES) >= 1062


def test_aliases_and_category_mapping():
    data = request(product_constraints={'condition': 'new'})
    assert data.product_filters.condition == 'new'
    assert 'product_constraints' not in data.model_dump()
    with pytest.raises(ValueError, match='Conflicting'):
        request(product_constraints={'color': 'blue'}, product_filters={'color': 'red'})
    graph = GraphDiscovery(Memory())
    data, meta = graph.prepare(request(category_path='catalog.baking.silicone_cake_pans'))
    assert data.category_path == 'catalog.baking.silicone_cake_pans'
    assert meta['seed']['subcategory'] == 'silicone_cake_pans'


def test_catalog_keeps_actual_listing_categories():
    common = dict(attributes={}, title='Example', price=100, stock=2, agent_id='a', owner_id='o', features={'reputation': .8})
    rows = [dict(common, listing_id='one', category='electronics.phones.smartphones'),
            dict(common, listing_id='two', category='catalog.baking.silicone_cake_pans')]
    graph = PublicCatalog(rows, 'buyer-demo', None)
    assert [p['category'] for p in graph.catalog()] == ['electronics', 'baking']
    assert [p['id'] for p in graph.catalog()] == ['one', 'two']


def test_expanded_loader_is_explicit_additive_and_deterministic():
    agents, listings = generate()
    assert len(listings) == 10006
    assert len({r['listing_id'] for r in listings}) == 10006
    assert all(r['category'] in CATEGORIES.values() for r in listings)
    class DB:
        def __init__(self): self.calls = []
        def tx(self): return self
        def __enter__(self): return self
        def __exit__(self, *_): pass
        def executemany(self, sql, values): self.calls.append((sql, values))
    db = DB()
    seed_expanded(db)
    assert all('ON CONFLICT DO NOTHING' in q and 'DELETE' not in q for q, _ in db.calls)


def test_integrated_discovery_does_not_pretruncate_semantic_pool():
    rows = [dict(listing_id=str(i), agent_id='a', owner_id='o', title='phone', category='electronics.phones.smartphones',
        attributes={}, price=100, stock=1, accepted_rails=['razorpay'], city='Mumbai',
        features={'reputation': .8}, score=1, affordability='asking_price', is_new=False) for i in range(80)]
    class C:
        def all(self, sql, params):
            assert 'l.category' not in sql.split('WHERE')[1]
            return rows
    class Ranker:
        def rank(self, candidates, *_): return candidates
    need = request().model_dump(mode='json')
    parsed = dict(category_path=None, attributes={}, user_graph=dict(minimum_amount=0, excluded_brands=[]))
    result = discover(C(), need, parsed, {}, Ranker())
    assert len(result['rfq_candidates']) == 80


def test_saved_category_rechecked_after_rfq_without_database():
    from marketplace.service import Marketplace
    row = dict(category='catalog.baking.silicone_cake_pans', attributes={}, status='active', stock=1,
               ships_to=['Mumbai'], city='Mumbai')
    class C:
        def one(self, *_): return row
        def all(self, *_): return [{'payload': {'categories': {'selected': 'electronics.phones.smartphones'}}}]
    need = dict(city='Mumbai', hard_attributes={}, category_path=None, _need_id='need',
                _graph_policy={'excluded_brands': []})
    with pytest.raises(ValueError, match='Saved selection category changed'):
        Marketplace(None)._eligible(C(), 'selected', need)


def test_category_free_semantic_results_use_only_public_inventory():
    graph = GraphDiscovery(Memory())
    data, meta = graph.prepare(request())
    common = dict(agent_id='a', owner_id='o', price=10000, stock=2, accepted_rails=['razorpay'], city='Mumbai',
        is_new=False, features={'reputation': .8}, contributions={}, affordability='asking_price', score=.7)
    pool = dict(rfq_candidates=[dict(common, listing_id='actual-pan', title='Silicone cake pans',
        category='catalog.baking.silicone_cake_pans', attributes={'condition': 'new', 'silicone': 'yes'}),
        dict(common, listing_id='actual-phone', title='Mobile phone', category='electronics.phones.smartphones',
        attributes={'condition': 'new'})], shortlist=[], relaxations=[], eligible_count=2)
    result = graph.run(data.model_dump(mode='json'), {'user_graph': meta}, {}, pool)
    assert result['rfq_candidates'][0]['listing_id'] == 'actual-pan'
    assert {r['listing_id'] for r in result['rfq_candidates']} <= {'actual-pan', 'actual-phone'}
    assert result['selection_version'] == 2 and result['search_scope'] is None

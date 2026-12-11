import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from commerce.models import UserContext
from marketplace.db import isolated_database, loads, dumps
from marketplace.models import ProfileInput
from marketplace.seed import seed
from marketplace.service import Marketplace
from marketplace.user_graph import GraphDiscovery, GraphNeedInput, to_paise
from marketplace.user_memory import EventMemory, FixtureMemory, sync_purchases


def request(now, **changes):
    data = dict(text='phone with battery life', city='Mumbai',
                limits=dict(max_amount=4000000, allowed_rails=['razorpay'],
                            expires_at=now + timedelta(hours=1)))
    data.update(changes)
    return GraphNeedInput(**data)


@pytest.fixture
def env():
    with isolated_database() as db:
        seed(db)
        now = [datetime(2026, 10, 11, tzinfo=timezone.utc)]
        app = Marketplace(db, clock=lambda: now[0], user_graph=GraphDiscovery(EventMemory(db)))
        yield app, now


class EmptyMemory:
    def context(self, buyer_id, category, query): return UserContext(user_id=buyer_id)
    def purchases(self, buyer_id): return []


def test_live_shopper_defaults_without_model_loading():
    from commerce.model_config import SHOPPER_MODEL
    from commerce.search import SmokeEncoder, SmokeReranker
    graph = GraphDiscovery(EmptyMemory(), mode='live', encoder=SmokeEncoder(), reranker=SmokeReranker())
    assert SHOPPER_MODEL == 'qwen3:1.7b'
    assert graph.parser.agent.model.model_name == SHOPPER_MODEL
    assert graph.controller.agent.model.model_name == SHOPPER_MODEL


def test_contract_money_and_category():
    assert to_paise('123.45') == 12345
    for bad in ('1.001', 'NaN', '-1'):
        with pytest.raises(ValueError): to_paise(bad)
    graph = GraphDiscovery(EmptyMemory())
    now = datetime.now(timezone.utc)
    normalized, meta = graph.prepare(request(now, text='Samsung phone',
        product_constraints={'max_price': 30000, 'brand': 'Samsung'}))
    assert normalized.limits.max_amount == 3000000
    assert normalized.category_path == 'electronics.phones.smartphones'
    assert normalized.hard_attributes['brand'] == 'Samsung'
    assert meta['intent']['raw_filters']['max_price'] is None
    with pytest.raises(ValueError, match='Conflicting'):
        graph.prepare(request(now, text='Samsung phone', product_constraints={'brand': 'Apple'}))
    with pytest.raises(ValueError, match='IN'):
        graph.prepare(request(now, product_constraints={'region': 'US'}))
    assert graph.prepare(request(now, text='camera'))[0].category_path == 'catalog.electronics.cameras'
    with pytest.raises(ValueError, match='private budget'):
        graph.prepare(request(now, text='phone under 30000', category_path='electronics.phones.smartphones'))
    assert graph.prepare(request(now, text='tablet'))[0].category_path == 'electronics.tablets.android'


def test_fixture_history_requires_explicit_owner_binding():
    root = Path(__file__).resolve().parents[1] / 'agentic_commerce/data'
    memory = FixtureMemory(root, {'buyer-a': 'user_demo'})
    known = memory.context('buyer-a', 'electronics/smartphones', 'phone')
    assert known.user_id == 'buyer-a' and known.preferences
    assert not memory.context('buyer-b', 'electronics/smartphones', 'phone').preferences
    assert known.typical_price is None


def test_graph_to_deal_to_history(env):
    app, now = env
    # Make one feature real in authoritative inventory for purchase feedback.
    with app.db.tx() as c:
        c.execute("UPDATE listings SET attributes=attributes || ?::jsonb WHERE category=?::ltree",
                  (dumps({'battery_life': 'yes'}), 'electronics.phones.smartphones'))
    nid = app.create_graph_need(request(now[0]))['need_id']
    result = app.discovery(nid)
    assert result['status'] in {'ready', 'low_confidence'}
    assert result['trace'] and result['discovery_id']
    assert all(r['category'] == 'electronics.phones.smartphones' for r in result['rfq_candidates'])
    assert all('match' in r and 'score' in r for r in result['rfq_candidates'])
    assert 'min_acceptable_price' not in json.dumps(result)
    assert 'max_amount' not in json.dumps(result)
    assert all(r['price'] <= 4000000 for r in result['shortlist'])
    rfq = app.start_rfq(nid, deadline_seconds=10, discovery_id=result['discovery_id'])
    with app.db.tx() as c:
        invited = c.all('SELECT listing_id FROM rfq_candidates WHERE rfq_id=?', (rfq['rfq_id'],))
    assert {r['listing_id'] for r in invited} == {r['listing_id'] for r in result['rfq_candidates']}
    app.mock_quotes(rfq['rfq_id'])
    assert app.rfq(rfq['rfq_id'])['quotes'] == []
    now[0] += timedelta(seconds=11)
    app.unseal(rfq['rfq_id'])
    thread = app.threads(rfq['rfq_id'])[0]
    app.negotiate(thread['thread_id'])
    did = app.accept(thread['thread_id'])['deal_id']
    app.hold(did)
    assert not EventMemory(app.db).purchases('buyer-demo')
    # History uses the accepted inventory snapshot, not later seller edits.
    with app.db.tx() as c:
        c.execute("UPDATE listings SET attributes=attributes - 'battery_life' WHERE listing_id=?",
                  (thread['listing_id'],))
    app.confirm(did); app.confirm(did)
    memory = EventMemory(app.db)
    assert len(memory.purchases('buyer-demo')) == 1
    assert not memory.purchases('somebody-else')
    context = memory.context('buyer-demo', 'electronics/smartphones', 'phone')
    assert any(p.attribute == 'battery life' for p in context.preferences)
    assert app.deal(did)['settlement_status'] == 'RELEASED'


def test_missing_features_are_advisory_but_brand_is_hard(env):
    app, now = env
    nid = app.create_graph_need(request(now[0], text='Samsung phone', features=['water resistant']))['need_id']
    result = app.discovery(nid)
    assert result['status'] == 'low_confidence'
    assert result['rfq_candidates']
    for r in result['rfq_candidates']:
        assert r['attributes']['brand'] == 'Samsung'
        assert 'water resistant' in r['match']['missing_attributes']
        assert r['match']['confidence'] < .5


def test_rfq_snapshot_survives_restart_and_rechecks_stock(env):
    app, now = env
    nid = app.create_graph_need(request(now[0], text='phone'))['need_id']
    with pytest.raises(ValueError, match='Run discovery'): app.start_rfq(nid)
    result = app.discovery(nid)
    removed = result['rfq_candidates'][0]['listing_id']
    with app.db.tx() as c: c.execute('UPDATE listings SET stock=0 WHERE listing_id=?', (removed,))
    restarted = Marketplace(app.db, clock=app.clock)
    rfq = restarted.start_rfq(nid, discovery_id=result['discovery_id'])
    with app.db.tx() as c:
        ids = {r['listing_id'] for r in c.all('SELECT listing_id FROM rfq_candidates WHERE rfq_id=?', (rfq['rfq_id'],))}
    assert removed not in ids
    assert ids == {r['listing_id'] for r in result['rfq_candidates']} - {removed}


def test_snapshot_cannot_be_used_for_another_buyer(env):
    app, now = env
    first = app.create_graph_need(request(now[0]))['need_id']
    result = app.discovery(first)
    buyer = app.profile(ProfileInput(name='Another buyer'))['buyer_id']
    second = app.create_graph_need(request(now[0], buyer_id=buyer))['need_id']
    with pytest.raises(ValueError, match='Run discovery'):
        app.start_rfq(second, discovery_id=result['discovery_id'])


def test_no_match_does_not_broaden_category(env):
    app, now = env
    with app.db.tx() as c:
        c.execute("UPDATE listings SET stock=0 WHERE category='electronics.phones.smartphones'::ltree")
    nid = app.create_graph_need(request(now[0]))['need_id']
    result = app.discovery(nid)
    assert result['status'] == 'no_match' and result['rfq_candidates'] == []
    assert 'parent_category' not in result['relaxations']
    with pytest.raises(ValueError, match='No qualified'): app.start_rfq(nid)


def test_graph_outage_has_explicit_warning_and_preserves_policy(env):
    app, now = env
    class BrokenMemory(EmptyMemory):
        def context(self, *args): raise ConnectionError('graph unavailable')
    app.user_graph = GraphDiscovery(BrokenMemory())
    nid = app.create_graph_need(request(now[0], text='Samsung phone'))['need_id']
    result = app.discovery(nid)
    assert result['status'] == 'low_confidence'
    assert any('ConnectionError' in w for w in result['warnings'])
    assert all(r['attributes']['brand'] == 'Samsung' for r in result['rfq_candidates'])


def test_graph_calls_receive_no_private_price_limits(env):
    app, now = env
    from commerce.react_controller import ScriptedController
    from commerce.llm import SmokeJudge
    calls = []
    class Controller(ScriptedController):
        async def run(self, tools):
            calls.append(tools.state.request.model_dump())
            return await super().run(tools)
    class Judge(SmokeJudge):
        async def judge(self, state, questions):
            calls.append(state)
            return await super().judge(state, questions)
    app.user_graph = GraphDiscovery(EventMemory(app.db), controller=Controller(), judge=Judge())
    nid = app.create_graph_need(request(now[0], product_constraints={'max_price': 31234.56}))['need_id']
    result = app.discovery(nid)
    serialized = json.dumps([calls, result])
    assert '31234.56' not in serialized and '3123456' not in serialized
    assert 'min_acceptable_price' not in serialized and 'max_amount' not in serialized


def test_outbox_failure_retries_and_deduplicates(env):
    app, now = env
    from marketplace.db import event
    payload = dict(deal_id='test-deal', buyer_id='buyer-demo', listing_id='l001',
                   category='electronics/smartphones', features=['battery life'],
                   amount=10000, currency='INR', completed_at=now[0].isoformat())
    with app.db.tx() as c: event(c, 'test-deal', 'graph.purchase_ready', payload, now[0])
    class Sink:
        failed = True
        rows = {}
        def apply(self, data):
            if self.failed: raise ConnectionError('offline')
            self.rows[data['deal_id']] = data
    sink = Sink()
    assert sync_purchases(app.db, sink, app.clock) == {'synced': 0, 'failed': 1}
    sink.failed = False
    assert sync_purchases(app.db, sink, app.clock) == {'synced': 1, 'failed': 0}
    assert sync_purchases(app.db, sink, app.clock) == {'synced': 0, 'failed': 0}
    assert len(sink.rows) == 1


def test_fixed_constraints_rechecked_at_acceptance(env):
    app, now = env
    nid = app.create_graph_need(request(now[0], text='phone'))['need_id']
    result = app.discovery(nid)
    rfq = app.start_rfq(nid, deadline_seconds=1, discovery_id=result['discovery_id'])
    app.mock_quotes(rfq['rfq_id']); now[0] += timedelta(seconds=2); app.unseal(rfq['rfq_id'])
    thread = app.threads(rfq['rfq_id'])[0]
    with app.db.tx() as c:
        c.execute("UPDATE listings SET category='electronics.laptops.ultrabooks' WHERE listing_id=?", (thread['listing_id'],))
    with pytest.raises(ValueError, match='category'): app.accept(thread['thread_id'])


def test_above_cap_listing_becomes_affordable_only_after_unseal(env):
    app, now = env
    with app.db.tx() as c:
        c.execute('UPDATE listings SET stock=0')
        c.execute("UPDATE listings SET stock=2 WHERE listing_id='l007'")
    data = request(now[0], text='phone', limits=dict(max_amount=3000000,
        allowed_rails=['razorpay'], expires_at=now[0]+timedelta(hours=1)))
    nid = app.create_graph_need(data)['need_id']
    before = app.discovery(nid)
    assert before['shortlist'] == []
    assert before['rfq_candidates'][0]['affordability'] == 'quote_required'
    rfq = app.start_rfq(nid, deadline_seconds=1, min_quotes=1, discovery_id=before['discovery_id'])
    app.mock_quotes(rfq['rfq_id'])
    assert app.discovery(nid)['shortlist'] == []
    now[0] += timedelta(seconds=2)
    app.unseal(rfq['rfq_id'])
    after = app.discovery(nid)
    assert after['shortlist'][0]['affordability'] == 'eligible_quote'
    assert after['shortlist'][0]['quote_price'] <= 3000000


def test_integrated_api_request_and_rfq(env):
    from fastapi.testclient import TestClient
    from marketplace.api import create_app
    app, now = env
    from marketplace.auth import CurrentUser, current_user
    api = create_app(db=app.db, service=app)
    api.dependency_overrides[current_user] = lambda: CurrentUser(id='buyer-demo', email='demo@example.test')
    with TestClient(api) as client:
        response = client.post('/api/integrated/needs', json=request(now[0], text='phone').model_dump(mode='json'))
        assert response.status_code == 200
        nid = response.json()['need_id']
        response = client.get(f'/api/needs/{nid}/discovery')
        assert response.status_code == 200 and response.json()['rfq_candidates']
        did = response.json()['discovery_id']
        response = client.post(f'/api/needs/{nid}/rfqs', json={'discovery_id': did})
        assert response.status_code == 200 and response.json()['status'] == 'SEALED'


def test_history_changes_ranking_without_making_preferences_hard():
    from commerce.models import Preference
    class PersonalMemory(EmptyMemory):
        def context(self, buyer_id, category, query):
            return UserContext(user_id=buyer_id, default_region='IN', preferences=[
                Preference(attribute='good camera', weight=1, evidence=['review:owned-review'])])
    graph = GraphDiscovery(PersonalMemory())
    data, meta = graph.prepare(request(datetime.now(timezone.utc), text='phone'))
    common = dict(agent_id='a', owner_id='o', title='Phone', category='electronics.phones.smartphones',
        city='Mumbai', price=2000000, stock=2, accepted_rails=['razorpay'], is_new=False,
        features={'reputation': .8}, contributions={}, affordability='asking_price')
    pool = dict(rfq_candidates=[
        dict(common, listing_id='ordinary', score=.81, attributes={'condition': 'new'}),
        dict(common, listing_id='camera', score=.8, attributes={'condition': 'new', 'good_camera': 'yes'})
    ], shortlist=[], relaxations=[], eligible_count=2)
    result = graph.run(data.model_dump(mode='json'), {'user_graph': meta}, {}, pool)
    assert [r['listing_id'] for r in result['rfq_candidates']] == ['camera', 'ordinary']
    assert result['rfq_candidates'][0]['score'] < result['rfq_candidates'][1]['score']
    assert result['rfq_candidates'][0]['match']['score_components']['user_context_fit'] == 1


def test_expanded_category_free_selection_and_late_category_change(env):
    """Database-backed acceptance case; deferred until integration verification."""
    from marketplace.expanded_seed import seed_expanded
    app, now = env
    seed_expanded(app.db)
    with app.db.tx() as c:
        first_count = c.one('SELECT count(*) AS n FROM listings')['n']
    seed_expanded(app.db)
    with app.db.tx() as c:
        assert c.one('SELECT count(*) AS n FROM listings')['n'] == first_count
    nid = app.create_graph_need(request(now[0], text='silicone pans for baking cakes'))['need_id']
    result = app.discovery(nid)
    assert result['search_scope'] is None and result['selection_version'] == 2
    assert result['rfq_candidates'][0]['category'] == 'catalog.baking.silicone_cake_pans'
    selected = result['rfq_candidates'][0]['listing_id']
    app.start_rfq(nid, discovery_id=result['discovery_id'])
    with app.db.tx() as c:
        c.execute('UPDATE listings SET category=? WHERE listing_id=?', ('electronics.phones.smartphones', selected))
        need, _, limits, _ = app._need(c, nid)
        with pytest.raises(ValueError, match='Saved selection category changed'):
            app._rfq_eligible(c, selected, need, limits)


def test_expanded_fixed_category_and_iphone_filters(env):
    """Database-backed category mapping and family-filter regression."""
    from marketplace.expanded_seed import seed_expanded
    app, now = env
    seed_expanded(app.db)
    nid = app.create_graph_need(request(now[0], text='silicone cake pans',
        category_path='catalog.baking.silicone_cake_pans'))['need_id']
    result = app.discovery(nid)
    assert result['rfq_candidates']
    assert all(r['category'] == 'catalog.baking.silicone_cake_pans' for r in result['rfq_candidates'])
    nid = app.create_graph_need(request(now[0], text='iPhone refurbished'))['need_id']
    result = app.discovery(nid)
    assert result['rfq_candidates']
    assert all(r['attributes']['model'].startswith('iPhone ') and r['attributes']['condition'] == 'refurbished'
               for r in result['rfq_candidates'])

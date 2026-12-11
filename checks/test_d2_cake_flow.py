"""W3 end to end on an isolated database schema, MockLedger only (no payment rail).

need -> discovery (Sugar Rush rejected, Crumbs verified) -> RFQ -> quote ₹2,400
-> negotiate -> agree ₹2,050 -> hold -> confirm -> release. Plus: the private floor never
appears in responses, events, stored rows, buyer-model inputs or logs.
"""
import json
import logging
import re
from datetime import datetime, timedelta, timezone

import pytest

from marketplace.db import isolated_database, loads
from marketplace.models import NeedInput
from marketplace.onboarding import DEMO_BUYER_ID, OnboardingService, seed_demo_user
from marketplace.seed import seed
from marketplace.sellers.negotiation import AnchoredBuyerNegotiator
from marketplace.sellers.seed import CAKE_CATEGORY, seed_cake_shops
from marketplace.sellers.verification import fake_verifier
from marketplace.service import Marketplace

START = datetime(2026, 12, 3, 6, 30, tzinfo=timezone.utc)  # Thursday 12:00 IST
FLOOR_PATTERN = re.compile(r'(?<![0-9a-fA-F])1,?950(?:00)?(?![0-9a-fA-F])')
CAKE = {'guests': '15', 'message': 'Happy Birthday Riya', 'delivery_date': '2026-12-05',
        'delivery_window': '16:00-18:00'}


class RecordingBuyer(AnchoredBuyerNegotiator):
    """Stands in for the buyer model: records exactly what a model would receive."""
    def __init__(self):
        super().__init__(); self.inputs = []

    def propose(self, history, offer):
        self.inputs.append(json.dumps({'history': history, 'offer': offer.model_dump(mode='json')}, default=str))
        return super().propose(history, offer)


@pytest.fixture
def env():
    with isolated_database() as db:
        seed(db)
        assert seed_cake_shops(db)['created'] and seed_cake_shops(db) == {'created': False}
        now = [START]
        seed_demo_user(OnboardingService(db, clock=lambda: now[0]))
        buyer = RecordingBuyer()
        app = Marketplace(db, clock=lambda: now[0], negotiator=buyer, seller_verifier=fake_verifier({'crumbs'}))
        yield app, now, buyer


def cake_need(app, attributes=CAKE, hard=None):
    return app.create_need(NeedInput(
        buyer_id=DEMO_BUYER_ID, text='Custom birthday cake for the party', city='Bengaluru',
        category_path=CAKE_CATEGORY, attributes=dict(attributes), local_only=True,
        hard_attributes=hard if hard is not None else {'eggless': 'true', 'flavour': 'chocolate'},
        limits=dict(max_amount=300000, allowed_rails=['crypto'], expires_at=app.clock() + timedelta(days=3))))['need_id']


def test_cake_negotiation_end_to_end(env, caplog):
    caplog.set_level(logging.DEBUG)
    app, now, buyer = env
    responses = []
    need_id = cake_need(app)

    found = app.discovery(need_id); responses.append(found)
    assert [r['listing_id'] for r in found['rfq_candidates']] == ['crumbs-chocolate']
    assert found['rfq_candidates'][0]['identity']['verified'] is True
    rejected = {r['listing_id']: r['reasons'] for r in found['rejected_sellers']}
    assert list(rejected) == ['sugar-rush-chocolate']
    assert 'not in the agent registry' in rejected['sugar-rush-chocolate'][0]

    rfq = app.start_rfq(need_id, deadline_seconds=10, min_quotes=1); responses.append(rfq)
    with app.db.tx() as c:
        assert [r['listing_id'] for r in c.all('SELECT listing_id FROM rfq_candidates WHERE rfq_id=?', (rfq['rfq_id'],))] == ['crumbs-chocolate']
    responses.append(app.mock_quotes(rfq['rfq_id']))
    now[0] += timedelta(seconds=11)
    opened = app.unseal(rfq['rfq_id']); responses.append(opened)
    assert opened['status'] == 'OPEN' and [q['offer']['price'] for q in opened['quotes']] == [240000]
    assert 'Happy Birthday Riya' in opened['quotes'][0]['offer']['terms']

    thread_id = app.threads(rfq['rfq_id'])[0]['thread_id']
    for _ in range(3):
        now[0] += timedelta(seconds=1)  # messages.created_at is TEXT; distinct seconds keep the transcript ordered
        responses.append(app.negotiate(thread_id))
    thread = app.threads(rfq['rfq_id'])[0]; responses.append(thread)
    # threads() sorts TEXT timestamps with the database collation (pre-existing); order by parsed time here.
    messages = sorted(thread['messages'], key=lambda m: datetime.fromisoformat(m['created_at']))
    prices = [(m['role'], m['offer']['price']) for m in messages if m['offer']]
    assert prices == [('seller', 240000), ('buyer', 180000), ('seller', 220000), ('buyer', 200000),
                      ('seller', 205000), ('buyer', 205000), ('seller', 205000)]
    assert messages[-1]['text'].startswith('Deal at ₹2,050')

    deal_id = app.accept(thread_id)['deal_id']
    responses.append(app.hold(deal_id))
    assert app.deal(deal_id)['settlement_status'] == 'HELD'
    responses.append(app.confirm(deal_id))
    final = app.deal(deal_id); responses.append(final)
    assert (final['state'], final['amount'], final['settlement_status']) == ('RELEASED', 205000, 'RELEASED')
    assert {'deal.agreed', 'settlement.hold', 'deal.confirmed', 'settlement.release'} <= {e['kind'] for e in final['events']}
    assert all(e['payload'].get('adapter', 'MockLedger') == 'MockLedger' for e in final['events'])

    # The private floor (₹1,950) is nowhere: responses, every stored row, model inputs, logs.
    with app.db.tx() as c:
        stored = {t: c.all(f'SELECT * FROM {t}') for t in
                  ('events', 'messages', 'quotes', 'threads', 'deals', 'settlement_operations', 'rfqs', 'needs')}
    for label, blob in [('responses', json.dumps(responses, default=str, ensure_ascii=False)),
                        ('stored', json.dumps(stored, default=str, ensure_ascii=False)),
                        ('model inputs', '\n'.join(buyer.inputs)), ('logs', caplog.text)]:
        assert not FLOOR_PATTERN.search(blob), label
        assert 'floor' not in blob.lower(), label
    assert len(buyer.inputs) == 3


def test_eggless_profile_rejects_non_eggless_listing_even_without_hard_attribute(env):
    app, _, _ = env
    found = app.discovery(cake_need(app, attributes={**CAKE, 'flavour': 'black forest'}, hard={}))
    reasons = {r['listing_id']: r['reasons'] for r in found['rejected_sellers']}
    assert reasons['crumbs-black-forest'] == ['not eggless']
    assert 'crumbs-black-forest' not in [r['listing_id'] for r in found['rfq_candidates'] + found['shortlist']]


def test_unverified_seller_never_quotes(env):
    app, now, _ = env
    app.sellers._verifier = fake_verifier(set())  # verification now fails for every simulated seller
    need_id = cake_need(app)
    assert app.discovery(need_id)['rfq_candidates'] == []
    with pytest.raises(ValueError, match='No qualified sellers'):
        app.start_rfq(need_id, deadline_seconds=10, min_quotes=1)


def test_menu_rejection_is_recorded_without_a_quote(env):
    app, now, _ = env
    need_id = cake_need(app, attributes={**CAKE, 'delivery_date': '2026-12-03', 'delivery_window': '18:00-20:00'})
    rfq = app.start_rfq(need_id, deadline_seconds=10, min_quotes=1)
    assert app.mock_quotes(rfq['rfq_id'])['received'] == 0
    with app.db.tx() as c:
        payload = loads(c.one("SELECT payload FROM events WHERE aggregate_id=? AND kind='seller.quote_rejected'", (rfq['rfq_id'],))['payload'])
    assert 'too soon' in payload['reasons'][0]


def test_registry_status_is_rechecked_at_hold_with_the_default_verifier(env):
    app, now, _ = env
    app.sellers._verifier = None  # the default: verify against the agents table
    need_id = cake_need(app)
    rfq = app.start_rfq(need_id, deadline_seconds=10, min_quotes=1)
    app.mock_quotes(rfq['rfq_id']); now[0] += timedelta(seconds=11)
    app.unseal(rfq['rfq_id'])
    thread_id = app.threads(rfq['rfq_id'])[0]['thread_id']
    deal_id = app.accept(thread_id)['deal_id']
    with app.db.tx() as c:  # whichever seller won the deal is suspended after agreement
        c.execute("UPDATE agents SET status='suspended' WHERE agent_id=(SELECT l.agent_id FROM deals d "
                  "JOIN listings l ON l.listing_id=d.listing_id WHERE d.deal_id=?)", (deal_id,))
    with pytest.raises(ValueError, match='Hold refused'):
        app.hold(deal_id)
    assert app.deal(deal_id)['settlement_status'] == 'NONE'

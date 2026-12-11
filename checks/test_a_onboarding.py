"""A2: connect-once onboarding (about, taste, stores, guardrails, payment) with fakes for Stripe and Grok."""
from datetime import datetime, timezone
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from marketplace.auth import CurrentUser, current_user
from marketplace.core.contracts import TasteSuggestion
from marketplace.db import isolated_database, loads
from marketplace.onboarding import OnboardingService
from marketplace.onboarding_api import onboarding_router

NOW = datetime(2026, 12, 11, 10, 0, tzinfo=timezone.utc)
OWNER = 'basket-owner-1'


class FakePayments:
    mock = True

    def __init__(self):
        self.customers, self.intents, self.saved = [], [], True

    def verify_setup(self, customer_id):
        return self.saved

    def ensure_customer(self, buyer_id, email):
        self.customers.append((buyer_id, email))
        return f'cus_{buyer_id[:8]}'

    def create_setup_intent(self, customer_id):
        self.intents.append(customer_id)
        return f'seti_{len(self.intents)}_secret_abc'


class FakeProposer:
    def __init__(self):
        self.calls = []

    def __call__(self, *, chat, signals, llm):
        self.calls.append({'chat': chat, 'signals': signals, 'llm': llm})
        return [TasteSuggestion(category='cake', kind='likes_flavour', value='Chocolate', evidence='said "love chocolate"'),
                TasteSuggestion(category='snacks', kind='avoids_brand', value='Acme', evidence='hated Acme'),
                TasteSuggestion(category='cake', kind='dietary', value='eggless', evidence='no eggs please')]


@pytest.fixture(scope='module')
def db():
    with isolated_database() as database:
        yield database


@pytest.fixture
def world(db):
    conns = {OWNER: {}}
    pay, prop = FakePayments(), FakeProposer()
    svc = OnboardingService(db, lambda: NOW, connections=lambda owner: conns.get(owner, {}),
                            payment_setup=pay, taste_proposer=prop)
    buyer = svc.create(f'buyer-a2-{uuid4().hex[:10]}')['buyer_id']
    return svc, buyer, conns, pay, prop


def _connect(conns, provider, cid, status='connected_unreviewed'):
    conns[OWNER][provider] = {'status': status, 'connection_id': cid}


def test_steps_order_and_skips(world):
    svc, buyer, *_ = world
    state = svc.state(buyer)
    assert state['flow'] == ['about', 'taste', 'stores', 'guardrails', 'payment']
    assert state['missing'] == ['about', 'taste', 'stores', 'guardrails', 'payment'] and state['reconnect'] == []
    skippable = {s['step']: s['skippable'] for s in state['steps']}
    assert skippable == {'about_you': True, 'taste': True, 'delivery': True, 'guardrails': False}
    assert state['payment']['skippable'] is True
    for name in ('about', 'taste', 'stores', 'payment'):  # flow names are accepted as step names
        svc.skip_step(buyer, name)
    for name in ('guardrails',):
        with pytest.raises(ValueError):  # unskippable: the route maps this to 409
            svc.skip_step(buyer, name)
    state = svc.state(buyer)
    assert state['missing'] == ['guardrails']  # skipping is an answer, but guardrails stay required
    # re-saving overwrites instead of duplicating
    about = {'name': 'Asha', 'city': 'Bangalore'}
    svc.save_step(buyer, 'about', about)
    state = svc.save_step(buyer, 'about', {**about, 'household_size': 3})
    steps = [s['step'] for s in state['steps']]
    assert steps == ['about_you', 'taste', 'delivery', 'guardrails']
    assert [s for s in state['steps'] if s['step'] == 'about_you'][0]['data']['household_size'] == 3


def test_guardrails_are_positive_integer_paise_and_ordered(world):
    svc, buyer, *_ = world
    base = {'party_budget_paise': 600000, 'per_item_cap_paise': 250000}
    for bad in ({'per_order_cap_paise': 0, 'monthly_cap_paise': 100},
                {'per_order_cap_paise': 5000, 'monthly_cap_paise': -1},
                {'per_order_cap_paise': 200000, 'monthly_cap_paise': 100000},
                {'per_order_cap_paise': 50.5, 'monthly_cap_paise': 100000},
                {'per_order_cap_paise': 5000},  # both caps are required
                {}):
        with pytest.raises(ValueError):
            svc.save_step(buyer, 'guardrails', {**base, **bad})
    svc.save_step(buyer, 'guardrails', {**base, 'per_order_cap_paise': 100000, 'monthly_cap_paise': 100000})
    g = svc.guardrails(buyer)
    assert g['per_order_cap_paise'] == 100000 and g['monthly_cap_paise'] == 100000 and g['budget_paise'] == 600000


def test_store_connected_once_reused_by_tasks(world):
    svc, buyer, conns, *_ = world
    assert svc.connections_for(buyer) == {}
    svc.link_basket(buyer, OWNER)
    _connect(conns, 'zepto', 'conn-z1')
    _connect(conns, 'instamart', 'conn-i1', 'reviewed')
    conns[OWNER]['shopify'] = {'status': 'connecting', 'connection_id': 'conn-s1'}  # not usable yet
    assert svc.connections_for(buyer) == {'zepto': 'conn-z1', 'instamart': 'conn-i1'}
    svc.save_step(buyer, 'stores', {})  # nothing to choose: stores step records what is connected
    state = svc.state(buyer)
    assert 'stores' not in state['missing'] and state['reconnect'] == []
    # later tasks read the same connection and the user is never asked again
    assert svc.connections_for(buyer) == {'zepto': 'conn-z1', 'instamart': 'conn-i1'}
    assert 'stores' not in svc.state(buyer)['missing']


def test_expired_store_listed_in_reconnect_only(world):
    svc, buyer, conns, *_ = world
    svc.link_basket(buyer, OWNER)
    _connect(conns, 'zepto', 'conn-z1')
    _connect(conns, 'instamart', 'conn-i1')
    svc.save_step(buyer, 'stores', {})
    conns[OWNER]['zepto']['status'] = 'reconnect_required'
    state = svc.state(buyer)
    assert state['reconnect'] == ['zepto']
    assert 'stores' not in state['missing']  # onboarding is not re-run
    assert svc.connections_for(buyer) == {'instamart': 'conn-i1'}
    _connect(conns, 'zepto', 'conn-z2')  # reconnected
    assert svc.state(buyer)['reconnect'] == []


def test_payment_step_stores_customer_not_card_details(world, db):
    svc, buyer, _, pay, _ = world
    assert svc.payment_setup(buyer, 'asha@example.test')['mode'] == 'mock'
    first = svc.payment_setup(buyer, 'asha@example.test')
    second = svc.payment_setup(buyer, 'asha@example.test')
    assert first['client_secret'].startswith('seti_') and second['client_secret'] != first['client_secret']
    assert len(set(pay.intents)) == 1  # one customer reused
    with db.tx() as c:
        row = c.one('SELECT stripe_customer_id, taste_profile FROM buyer_agents WHERE buyer_id=?', (buyer,))
    assert row['stripe_customer_id'] == f'cus_{buyer[:8]}'
    assert 'secret' not in row['taste_profile'] and 'seti_' not in row['taste_profile']
    with pytest.raises(ValueError):  # the client cannot claim a saved card
        svc.save_step(buyer, 'payment', {'method_saved': True})
    pay.saved = False  # a verifier that finds no succeeded SetupIntent refuses completion
    with pytest.raises(ValueError, match='no saved card'):
        svc.payment_complete(buyer)
    pay.saved = True
    with pytest.raises(ValueError):
        svc.save_step(buyer, 'payment', {'card_number': '4242424242424242'})
    state = svc.payment_complete(buyer)
    assert state['payment']['status'] == 'complete' and state['payment']['method_saved'] is True
    assert 'payment' not in state['missing'] and state['payment']['customer'] is True
    assert svc.payment_complete(buyer)['payment']['status'] == 'complete'  # idempotent
    with db.tx() as c:
        events = str(c.all('SELECT payload FROM events WHERE aggregate_id=?', (buyer,)))
    assert 'seti_' not in events and 'cus_' not in events


def test_payment_not_configured_is_refused(db):
    svc = OnboardingService(db, lambda: NOW, connections=lambda owner: {})
    buyer = svc.create(f'buyer-a2-{uuid4().hex[:10]}')['buyer_id']
    with pytest.raises(RuntimeError):
        svc.payment_setup(buyer, 'x@example.test')


def test_taste_chat_suggestions_require_confirmation(world):
    svc, buyer, _, _, prop = world
    out = svc.propose_taste(buyer, chat=['I love chocolate', 'no eggs please'], signals=[{'k': 'v'}])
    assert prop.calls[0]['chat'] == ['I love chocolate', 'no eggs please']
    assert {s['kind'] for s in out['suggestions']} == {'likes_flavour', 'avoids_brand', 'dietary'}
    assert svc.state(buyer)['preferences'] == {}  # proposing saves nothing
    ids = {s['kind']: s['id'] for s in out['suggestions']}
    state = svc.confirm_taste(buyer, [ids['likes_flavour'], ids['avoids_brand']])
    taste = [s for s in state['steps'] if s['step'] == 'taste'][0]['data']
    assert taste['favourite_flavours'] == ['chocolate'] and taste['avoid_items'] == ['acme']
    assert state['hard_constraints']['dietary'] == []  # the unconfirmed one was not saved
    with pytest.raises(ValueError):  # ids not from this proposal
        svc.confirm_taste(buyer, ['bogus'])
    with pytest.raises(ValueError):  # a proposal is confirmed once
        svc.confirm_taste(buyer, [ids['dietary']])


def test_taste_routes_and_payment_routes_are_owner_scoped(db):
    pay, prop = FakePayments(), FakeProposer()
    svc = OnboardingService(db, lambda: NOW, connections=lambda o: {}, payment_setup=pay, taste_proposer=prop)
    app = FastAPI()
    app.include_router(onboarding_router(db, lambda: NOW, service=svc))
    me = CurrentUser(id=f'buyer-a2-{uuid4().hex[:10]}', email='me@example.test')
    other = CurrentUser(id=f'buyer-a2-{uuid4().hex[:10]}', email='o@example.test')
    svc.create(me.id)
    svc.create(other.id)
    app.dependency_overrides[current_user] = lambda: me
    client = TestClient(app)
    assert client.post(f'/api/onboarding/{other.id}/payment/setup').status_code == 403
    assert client.post(f'/api/onboarding/{other.id}/taste/suggest', json={'chat': ['x']}).status_code == 403
    body = client.post(f'/api/onboarding/{me.id}/payment/setup').json()
    assert body['client_secret'].startswith('seti_') and pay.customers == [(me.id, 'me@example.test')]
    assert client.post(f'/api/onboarding/{me.id}/payment/complete').status_code == 200
    sug = client.post(f'/api/onboarding/{me.id}/taste/suggest', json={'chat': ['I love chocolate']}).json()
    assert len(sug['suggestions']) == 3
    state = client.post(f'/api/onboarding/{me.id}/taste/confirm', json={'ids': [sug['suggestions'][0]['id']]}).json()
    assert state['preferences'] == {'flavour': 'chocolate'}
    bare = FastAPI()
    bare.include_router(onboarding_router(db, lambda: NOW, service=OnboardingService(db, lambda: NOW, connections=lambda o: {})))
    bare.dependency_overrides[current_user] = lambda: me
    assert TestClient(bare).post(f'/api/onboarding/{me.id}/payment/setup').status_code == 503


class RealishPayments:
    """Stripe-like: not mock, and (optionally) without verify_setup."""
    def ensure_customer(self, buyer_id, email): return 'cus_real'
    def create_setup_intent(self, customer_id): return 'seti_real_secret'


def test_complete_without_verifier_refused_outside_mock_mode(db, monkeypatch):
    monkeypatch.setenv('STRIPE_SECRET_KEY', 'sk_test_x')
    svc = OnboardingService(db, lambda: NOW, connections=lambda o: {}, payment_setup=RealishPayments())
    buyer = svc.create(f'buyer-a2-{uuid4().hex[:10]}')['buyer_id']
    assert svc.payment_setup(buyer, 'x@example.test')['mode'] == 'stripe'
    with pytest.raises(ValueError, match='no saved card'):
        svc.payment_complete(buyer)
    monkeypatch.delenv('STRIPE_SECRET_KEY')  # mock payments: no verifier needed
    assert svc.payment_complete(buyer)['payment']['status'] == 'complete'


def test_avoid_items_deduped_and_unknown_dietary_is_422(world):
    svc, buyer, *_ = world
    out = svc.propose_taste(buyer, chat=['x'])
    ids = {s['kind']: s['id'] for s in out['suggestions']}
    svc.confirm_taste(buyer, [ids['avoids_brand']])
    out = svc.propose_taste(buyer, chat=['x'])
    ids = {s['kind']: s['id'] for s in out['suggestions']}
    state = svc.confirm_taste(buyer, [ids['avoids_brand']])
    assert [s for s in state['steps'] if s['step'] == 'taste'][0]['data']['avoid_items'] == ['acme']
    from marketplace.onboarding import InvalidSuggestion
    class Odd(FakeProposer):
        def __call__(self, **kw):
            return [TasteSuggestion(category='cake', kind='dietary', value='keto', evidence='e')]
    svc.taste_proposer = Odd()
    odd = svc.propose_taste(buyer, chat=['x'])['suggestions'][0]['id']
    with pytest.raises(InvalidSuggestion):
        svc.confirm_taste(buyer, [odd])

"""Onboarding API against a unique temporary Supabase schema (never the application schema)."""
import pytest
from fastapi.testclient import TestClient

from marketplace.db import isolated_database, loads
from marketplace.onboarding import DEMO_BUYER_ID, OnboardingService, propose_preference_updates


@pytest.fixture(scope='module')
def db():
    with isolated_database() as database:
        yield database


@pytest.fixture(scope='module')
def client(db):
    from marketplace.api import create_app
    from marketplace.service import Marketplace
    with TestClient(create_app(db=db, service=Marketplace(db))) as test_client:
        yield test_client


def test_steps_one_and_two_round_trip(client, db):
    created = client.post('/api/onboarding')
    assert created.status_code == 201
    buyer = created.json()['buyer_id']
    assert all(s['status'] == 'pending' for s in created.json()['steps'])
    about = {'name': 'Asha', 'city': 'Bangalore', 'household_size': 4,
             'dietary': {'vegetarian': True, 'eggless': True, 'allergies': ['peanut']}}
    body = client.put(f'/api/onboarding/{buyer}/steps/about_you', json=about).json()
    assert body['hard_constraints']['dietary'] == ['eggless', 'vegetarian']
    taste = {'favourite_flavours': ['chocolate'], 'preferred_stores': ['Theobroma'],
             'avoid_items': ['fondant'], 'price_sensitivity': 'value'}
    body = client.put(f'/api/onboarding/{buyer}/steps/taste', json=taste).json()
    assert body['preferences'] == {'flavour': 'chocolate'} and body['weights']['price_fit'] == pytest.approx(.4)
    # Edit later: step 1 can be changed after completion.
    about['dietary']['vegetarian'] = False
    body = client.put(f'/api/onboarding/{buyer}/steps/about_you', json=about).json()
    assert body['hard_constraints']['dietary'] == ['eggless']
    state = client.get(f'/api/onboarding/{buyer}').json()
    assert {s['step']: s['status'] for s in state['steps']}['taste'] == 'complete'
    with db.tx() as c:
        row = c.one('SELECT name, taste_profile FROM buyer_agents WHERE buyer_id=?', (buyer,))
        kinds = [e['kind'] for e in c.all('SELECT kind, payload FROM events WHERE aggregate_id=?', (buyer,))]
        payloads = str(c.all('SELECT payload FROM events WHERE aggregate_id=?', (buyer,)))
    assert row['name'] == 'Asha' and loads(row['taste_profile'])['preferences'] == {'flavour': 'chocolate'}
    assert kinds.count('onboarding.step_saved') == 3 and 'peanut' not in payloads


def test_skip_validation_and_errors(client):
    buyer = client.post('/api/onboarding').json()['buyer_id']
    for step in ('about_you', 'taste', 'delivery', 'wallet', 'guardrails', 'identity'):
        assert client.post(f'/api/onboarding/{buyer}/steps/{step}/skip').status_code == 200
    state = client.get(f'/api/onboarding/{buyer}').json()
    assert state['ready_for_payment'] is False and state['missing_for_payment'] == ['wallet', 'guardrails']
    secret = '302e020100300506032b657004220420deadbeef'
    bad = client.put(f'/api/onboarding/{buyer}/steps/wallet', json={'hedera_account_id': secret, 'usdc_allowance_units': 1})
    assert bad.status_code == 422 and secret not in bad.text
    assert client.put(f'/api/onboarding/{buyer}/steps/nope', json={}).status_code == 404
    assert client.get('/api/onboarding/missing-buyer').status_code == 404
    ok = client.put(f'/api/onboarding/{buyer}/steps/identity', json={'erc8004_agent_id': '42'})
    assert ok.status_code == 200  # stored as unverified: live ERC-8004 reads are opt-in
    assert client.post(f'/api/onboarding/{buyer}/steps/identity/skip').status_code == 409


def test_wallet_and_guardrails_gate_payment(client):
    buyer = client.post('/api/onboarding').json()['buyer_id']
    state = client.put(f'/api/onboarding/{buyer}/steps/guardrails',
                       json={'party_budget_paise': 600000, 'per_item_cap_paise': 250000}).json()
    assert state['ready_for_payment'] is False and state['missing_for_payment'] == ['wallet']
    # A self-reported allowance is refused before any chain read; on-chain flows are in test_d3_onboarding_steps.
    claimed = client.put(f'/api/onboarding/{buyer}/steps/wallet',
                         json={'hedera_account_id': '0.0.5005', 'usdc_allowance_units': 75_000_000})
    assert claimed.status_code == 422
    assert client.get(f'/api/onboarding/{buyer}').json()['ready_for_payment'] is False


def test_demo_user_seed_is_idempotent(client):
    first = client.post('/api/onboarding/demo')
    second = client.post('/api/onboarding/demo').json()
    assert first.status_code == 201 and second['buyer_id'] == DEMO_BUYER_ID
    steps = {s['step']: s for s in second['steps']}
    assert steps['about_you']['data']['city'] == 'Bengaluru'
    assert second['hard_constraints']['dietary'] == ['eggless']
    assert second['preferences'] == {'flavour': 'chocolate'}
    assert steps['taste']['data']['price_sensitivity'] == 'balanced'
    assert steps['guardrails']['data']['party_budget_paise'] == 600000
    # No real wallet is invented for the demo: payment stays blocked until W1 supplies one.
    assert second['ready_for_payment'] is False and second['missing_for_payment'] == ['wallet']


def test_suggestions_saved_only_on_confirmation(db):
    service = OnboardingService(db)
    buyer = service.create()['buyer_id']
    picks = [{'deal_id': d, 'attributes': {'flavour': 'chocolate'}} for d in ('d1', 'd2')]
    suggestions = propose_preference_updates(picks)
    service.confirm_suggestions(buyer, suggestions, confirmed=False)
    assert 'confirmed_suggestions' not in service.profile(buyer).get('onboarding', {})
    service.confirm_suggestions(buyer, suggestions, confirmed=True)
    saved = service.profile(buyer)['onboarding']['confirmed_suggestions']
    assert [(s['value'], s['evidence']) for s in saved] == [('chocolate', ['d1', 'd2'])]

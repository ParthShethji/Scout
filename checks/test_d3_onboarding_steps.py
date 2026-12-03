"""Onboarding steps 3-6 through the API, against a unique temporary Supabase schema.

Chain reads use fakes; the provider connection store is the real ``baskets`` table.
"""
import hashlib
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from checks.test_d3_onboarding_chain import ACCOUNT, FakeMirror
from marketplace.basket_auth import TokenOwners
from marketplace.basket_repository import PostgresBasketRepository
from marketplace.db import isolated_database
from marketplace.onboarding import (DEMO_ANSWERS, DEMO_BUYER_ID, DEMO_IDENTITY, DEMO_WALLET, GuardrailsMissing,
                                    OnboardingService, seed_demo_user)
from marketplace.onboarding_api import onboarding_router

NOW = datetime(2026, 12, 3, 12, tzinfo=timezone.utc)
A, B = {'Authorization': 'Bearer tok-a'}, {'Authorization': 'Bearer tok-b'}
VERIFIED = SimpleNamespace(status='verified', verified=True, reasons=[], warnings=[],
                           agent_registry='eip155:296:0x8004A818BFB912233c491871b3d84c89A494BD9e',
                           agent_wallet='0x5271b52089ac671d2120189c7bb30b64e4a301a0')


@pytest.fixture(scope='module')
def db():
    with isolated_database() as database:
        yield database


@pytest.fixture(scope='module')
def service(db):
    return OnboardingService(db, lambda: NOW, mirror=FakeMirror(), identity_verifier=lambda agent: VERIFIED)


@pytest.fixture(scope='module')
def client(db, service):
    owners = TokenOwners({hashlib.sha256(t.encode()).hexdigest(): o for t, o in
                          (('tok-a', 'owner-a'), ('tok-b', 'owner-b'))})
    app = FastAPI()
    app.include_router(onboarding_router(db, service=service, basket_auth=owners))
    with TestClient(app) as test_client:
        yield test_client


def payloads(db, buyer):
    with db.tx() as c:
        return str(c.all('SELECT kind, payload FROM events WHERE aggregate_id=?', (buyer,)))


def test_delivery_reads_linked_connection_store(client, db):
    buyer = client.post('/api/onboarding').json()['buyer_id']
    assert client.get(f'/api/onboarding/{buyer}').json()['delivery']['state'] == 'not_linked'
    assert client.put(f'/api/onboarding/{buyer}/steps/delivery', json={}).status_code == 409
    assert client.put(f'/api/onboarding/{buyer}/basket-link').status_code == 401
    linked = client.put(f'/api/onboarding/{buyer}/basket-link', headers=A)
    assert linked.status_code == 200 and linked.json()['delivery']['linked'] is True and 'owner-a' not in linked.text
    assert linked.json()['delivery']['providers']['zepto']['state'] == 'disconnected'
    # Self-reported connection flags are refused; refs need a connected provider first.
    assert client.put(f'/api/onboarding/{buyer}/steps/delivery', json={'zepto_connected': True}).status_code == 422
    assert client.put(f'/api/onboarding/{buyer}/steps/delivery', json={'zepto_address_ref': 'addr_1'}).status_code == 409
    PostgresBasketRepository(db).mutate('owner-a', lambda b: b.setdefault('provider_connections', {}).update(
        zepto={'connection_id': 'conn-z', 'status': 'reviewed',
               'delivery': {'address_id': 'addr_1', 'label': 'Home', 'city': 'Bengaluru', 'version': 'v1'}}))
    wrong = client.put(f'/api/onboarding/{buyer}/steps/delivery', json={'zepto_address_ref': 'addr_9'})
    assert wrong.status_code == 409 and 'addr_9' not in wrong.text
    raw = client.put(f'/api/onboarding/{buyer}/steps/delivery', json={'zepto_address_ref': '12 MG Road, Bengaluru'})
    assert raw.status_code == 422 and 'MG Road' not in raw.text
    saved = client.put(f'/api/onboarding/{buyer}/steps/delivery', json={'zepto_address_ref': 'addr_1'}).json()
    assert saved['delivery']['providers']['zepto'] == {'state': 'reviewed', 'connected': True,
                                                       'address_selected': True, 'address_ref_current': True}
    assert 'Bengaluru' not in str(saved['delivery']) and 'Home' not in str(saved)
    # Only the linked owner can unlink; another owner cannot take over the link.
    assert client.put(f'/api/onboarding/{buyer}/basket-link', headers=B).status_code == 409
    assert client.delete(f'/api/onboarding/{buyer}/basket-link', headers=B).status_code == 404
    unlinked = client.delete(f'/api/onboarding/{buyer}/basket-link', headers=A).json()
    assert unlinked['delivery']['state'] == 'not_linked'
    events = payloads(db, buyer)
    assert 'onboarding.basket_linked' in events and 'owner-a' not in events and 'addr_1' not in events


def test_wallet_allowance_comes_from_chain(client, service):
    buyer = client.post('/api/onboarding').json()['buyer_id']
    client.put(f'/api/onboarding/{buyer}/steps/guardrails', json=DEMO_ANSWERS['guardrails'])
    claimed = client.put(f'/api/onboarding/{buyer}/steps/wallet',
                         json={'hedera_account_id': ACCOUNT, 'usdc_allowance_units': 75_000_000})
    assert claimed.status_code == 422
    service.mirror.down = True
    try:
        state = client.put(f'/api/onboarding/{buyer}/steps/wallet', json={'hedera_account_id': ACCOUNT}).json()
    finally:
        service.mirror.down = False
    wallet = {s['step']: s for s in state['steps']}['wallet']['data']
    assert wallet['status'] == 'unverified' and wallet['usdc_allowance_units'] is None
    assert state['ready_for_payment'] is False and state['missing_for_payment'] == ['wallet.unverified']
    state = client.post(f'/api/onboarding/{buyer}/wallet/refresh').json()
    wallet = {s['step']: s for s in state['steps']}['wallet']['data']
    assert (wallet['status'], wallet['usdc_allowance_units']) == ('verified', 1_794_120)
    assert state['ready_for_payment'] is True and state['missing_for_payment'] == []
    assert client.post('/api/onboarding/missing/wallet/refresh').status_code == 404


def test_identity_and_guardrails_accessor(client, service, db):
    buyer = client.post('/api/onboarding').json()['buyer_id']
    with pytest.raises(GuardrailsMissing):
        service.guardrails(buyer)
    bad = client.put(f'/api/onboarding/{buyer}/steps/guardrails',
                     json={'party_budget_paise': 100000, 'per_item_cap_paise': 200000})
    assert bad.status_code == 422
    client.put(f'/api/onboarding/{buyer}/steps/guardrails', json=DEMO_ANSWERS['guardrails'] | {'payment_mode': 'real'})
    assert service.guardrails(buyer) == {'budget_paise': 600000, 'per_item_cap_paise': 300000,
                                         'approval_mode': 'approve_final', 'payment_mode': 'real'}
    claimed = client.put(f'/api/onboarding/{buyer}/steps/identity', json={'erc8004_agent_id': '205', 'verified': True})
    assert claimed.status_code == 422
    identity = client.put(f'/api/onboarding/{buyer}/steps/identity', json={'erc8004_agent_id': '205'}).json()
    data = {s['step']: s for s in identity['steps']}['identity']['data']
    assert (data['status'], data['verified'], data['erc8004_agent_id']) == ('verified', True, '205')
    assert data['verified_at'] is not None
    events = payloads(db, buyer)
    assert '600000' not in events and '300000' not in events


def test_demo_seed_with_real_ids_is_ready(db, service):
    state = seed_demo_user(service, DEMO_WALLET, DEMO_IDENTITY)
    steps = {s['step']: s['data'] for s in state['steps']}
    assert state['buyer_id'] == DEMO_BUYER_ID and state['ready_for_payment'] is True
    assert steps['wallet']['hedera_account_id'] == '0.0.11711200' and steps['wallet']['usdc_allowance_units'] > 0
    assert steps['identity']['erc8004_agent_id'] == '205' and steps['identity']['verified'] is True
    assert state['delivery']['state'] == 'not_linked'
    events = payloads(db, DEMO_BUYER_ID)
    assert '600000' not in events and 'Demo host' not in events and 'eggless' not in events

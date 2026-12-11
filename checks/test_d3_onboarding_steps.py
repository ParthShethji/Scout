"""Onboarding delivery and guardrails through the API, against a unique temporary Supabase schema.

The provider connection store is the real ``baskets`` table.
"""
import hashlib
from datetime import datetime, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from marketplace.basket_auth import TokenOwners
from marketplace.basket_repository import PostgresBasketRepository
from marketplace.db import isolated_database
from marketplace.onboarding import (DEMO_ANSWERS, DEMO_BUYER_ID, GuardrailsMissing, OnboardingService,
                                    seed_demo_user)
from marketplace.onboarding_api import onboarding_router

NOW = datetime(2026, 12, 3, 12, tzinfo=timezone.utc)
A, B = {'Authorization': 'Bearer tok-a'}, {'Authorization': 'Bearer tok-b'}

@pytest.fixture(scope='module')
def db():
    with isolated_database() as database:
        yield database


@pytest.fixture(scope='module')
def service(db):
    return OnboardingService(db, lambda: NOW)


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


def test_guardrails_accessor(client, service, db):
    buyer = client.post('/api/onboarding').json()['buyer_id']
    with pytest.raises(GuardrailsMissing):
        service.guardrails(buyer)
    bad = client.put(f'/api/onboarding/{buyer}/steps/guardrails',
                     json={'party_budget_paise': 100000, 'per_item_cap_paise': 200000})
    assert bad.status_code == 422
    client.put(f'/api/onboarding/{buyer}/steps/guardrails', json=DEMO_ANSWERS['guardrails'] | {'payment_mode': 'real'})
    assert service.guardrails(buyer) == {'budget_paise': 600000, 'per_item_cap_paise': 300000,
                                         'approval_mode': 'approve_final', 'payment_mode': 'real',
                                         'per_order_cap_paise': 300000, 'monthly_cap_paise': 1200000,
                                         'per_merchant_cap_paise': 1200000, 'auto_approve_under_paise': 0,
                                         'ask_new_merchants': True, 'blocked_categories': []}
    events = payloads(db, buyer)
    assert '600000' not in events and '300000' not in events


def test_demo_seed_is_ready(db, service):
    state = seed_demo_user(service)
    assert state['buyer_id'] == DEMO_BUYER_ID and state['ready_for_payment'] is True
    assert [s['step'] for s in state['steps']] == ['about_you', 'taste', 'delivery', 'guardrails']
    assert state['delivery']['state'] == 'not_linked'
    events = payloads(db, DEMO_BUYER_ID)
    assert '600000' not in events and 'Demo host' not in events and 'eggless' not in events

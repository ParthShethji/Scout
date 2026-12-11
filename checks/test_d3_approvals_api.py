"""W4 approval routes against a unique temporary Supabase schema (never the application schema)."""
import hashlib
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from marketplace.approvals import ApprovalService
from marketplace.approvals_api import approvals_router
from marketplace.db import dumps, isolated_database
from marketplace.onboarding import DEMO_BUYER_ID

NOW = [datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)]
LIMITS = {'party_budget_paise': 600000, 'per_item_cap_paise': 300000, 'approval_mode': 'approve_final',
          'payment_mode': 'test'}


def comp(scope, total, tag='v1'):
    return {'scope': scope, 'content_hash': hashlib.sha256((scope + tag).encode()).hexdigest(),
            'total_paise': total, 'summary': {'title': scope}}


def plan_party(db, party):
    """Approvals are only for parties someone owns: record a planned party owned by the demo buyer."""
    with db.tx() as c:
        c.execute('INSERT INTO events VALUES (?,?,?,?,?)', (str(uuid4()), party, 'party.private',
                  dumps({'plan': {'buyer_id': DEMO_BUYER_ID}}), NOW[0].isoformat()))


def _planned(db, party):
    with db.tx() as c:
        return c.one('SELECT 1 AS x FROM events WHERE aggregate_id=?', (party,)) is not None


@pytest.fixture(scope='module')
def db():
    with isolated_database() as database:
        yield database


@pytest.fixture(scope='module')
def gate(db):
    return ApprovalService(db, guardrails=lambda c, p: dict(LIMITS), env={})


@pytest.fixture(scope='module')
def client(db, gate):
    app = FastAPI()
    app.include_router(approvals_router(db, clock=lambda: NOW[0], service=gate))
    with TestClient(app) as test_client:
        yield test_client


def test_party_approval_card_round_trip(client, gate, db):
    party = 'party-' + uuid4().hex[:8]
    plan_party(db, party)
    created = client.post('/api/approvals/requests', json={
        'party_id': party, 'components': [comp('cake_deal', 205000), comp('zepto_cart', 84000)]})
    assert created.status_code == 201
    body = created.json()
    assert body['status'] == 'pending' and body['mode'] == 'approve_final' and body['payment_mode'] == 'test'
    assert body['budget_remaining_paise'] == 600000 - 289000
    assert [c['summary'] for c in body['components']] == [{'title': 'cake_deal'}, {'title': 'zepto_cart'}]
    rid = body['request_id']
    assert client.get(f'/api/approvals/requests/{rid}').json()['status'] == 'pending'
    approved = client.post(f'/api/approvals/requests/{rid}/approve', json={'approved_by': 'owner'}).json()
    assert approved['status'] == 'approved' and len(approved['approvals']) == 2
    assert {a['approved_by'] for a in approved['approvals']} == {'owner'}
    assert gate.require(party_id=party, scope='zepto_cart', content_hash=comp('zepto_cart', 0)['content_hash'],
                        total_paise=84000, now=NOW[0]).request_id == rid
    again = client.post(f'/api/approvals/requests/{rid}/approve')
    assert again.status_code == 409 and again.json()['detail'] == {'code': 'approval_not_pending'}


def test_reject_expiry_and_error_mapping(client, db):
    party = 'party-' + uuid4().hex[:8]
    plan_party(db, party)
    rid = client.post('/api/approvals/requests', json={'party_id': party,
                                                       'components': [comp('cake_deal', 1)]}).json()['request_id']
    assert client.post(f'/api/approvals/requests/{rid}/reject').json()['status'] == 'rejected'
    stale = client.post('/api/approvals/requests', json={'party_id': party,
                                                         'components': [comp('cake_deal', 1)]}).json()['request_id']
    NOW[0] += timedelta(minutes=11)
    try:
        expired = client.post(f'/api/approvals/requests/{stale}/approve')
    finally:
        NOW[0] -= timedelta(minutes=11)
    assert expired.status_code == 409 and expired.json()['detail'] == {'code': 'approval_expired'}
    assert client.get('/api/approvals/requests/apr_missing').status_code == 404
    real = client.post('/api/approvals/requests', json={'party_id': party, 'payment_mode': 'real', 'run_id': 'r1',
                                                        'components': [comp('zepto_cart', 1)]})
    assert real.status_code == 409 and real.json()['detail'] == {'code': 'real_mode_not_enabled'}
    policy = client.post(f'/api/approvals/requests/{stale}/approve', json={'approved_by': 'policy'})
    assert policy.status_code == 422  # only the trusted-mode policy may approve as 'policy'


@pytest.mark.parametrize('body', [
    {'party_id': 'p', 'components': []},
    {'party_id': 'p', 'components': [{**comp('zepto_cart', 1), 'summary': {'budget': 1}}]},
    {'party_id': 'p', 'components': [comp('zepto_cart', 1), comp('zepto_cart', 2)]},
    {'party_id': 'p', 'mode': 'yolo', 'components': [comp('zepto_cart', 1)]},
    {'party_id': 'p', 'components': [comp('zepto_cart', 1)], 'budget_paise': 5},
])
def test_invalid_requests_are_refused(client, db, body):
    if not _planned(db, 'p'):
        plan_party(db, 'p')
    response = client.post('/api/approvals/requests', json=body)
    assert response.status_code == 422


def test_mounted_in_app(db):
    from marketplace.api import create_app
    from marketplace.service import Marketplace
    paths = set(create_app(db=db, service=Marketplace(db)).openapi()['paths'])
    assert {'/api/approvals/requests', '/api/approvals/requests/{request_id}',
            '/api/approvals/requests/{request_id}/approve', '/api/approvals/requests/{request_id}/reject'} <= paths

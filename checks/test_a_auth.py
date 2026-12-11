"""A1: the user seam. Real sign-in comes in V0; every user-scoped route already takes CurrentUser."""
import json
from datetime import datetime, timezone

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from marketplace.approvals_api import approvals_router
from marketplace.auth import CurrentUser, current_user, require_owner
from marketplace.db import isolated_database
from marketplace.onboarding import DEMO_BUYER_ID, OnboardingService, seed_demo_user
from marketplace.onboarding_api import onboarding_router
from marketplace.seed import seed
from marketplace.party_api import party_router
from marketplace.tasks_api import tasks_router

NOW = datetime(2026, 12, 3, 10, 0, tzinfo=timezone.utc)
OTHER = CurrentUser(id='buyer-other', email='other@example.test')
TEXT = 'birthday party for 10 people this Saturday at 7pm, budget 6000 rupees, cake and balloons'


@pytest.fixture(scope='module')
def db():
    with isolated_database() as database:
        seed_demo_user(OnboardingService(database, lambda: NOW))
        OnboardingService(database, lambda: NOW).create(OTHER.id)
        yield database


@pytest.fixture
def app(db):
    app = FastAPI()
    app.include_router(onboarding_router(db, lambda: NOW))
    app.include_router(approvals_router(db, clock=lambda: NOW))
    app.include_router(party_router(db, clock=lambda: NOW, client=None))
    app.include_router(tasks_router(db, clock=lambda: NOW, env={}, planner_client=None))
    yield app
    app.dependency_overrides.pop(current_user, None)


def test_current_user_defaults_to_demo_buyer():
    user = current_user(None)
    assert user.id == DEMO_BUYER_ID and user.email


def test_require_owner():
    require_owner(OTHER, OTHER.id)
    with pytest.raises(HTTPException) as err:
        require_owner(OTHER, DEMO_BUYER_ID)
    assert err.value.status_code == 403


def test_routes_use_current_user(app):
    seen = []
    app.dependency_overrides[current_user] = lambda: (seen.append(1), OTHER)[1]
    client = TestClient(app)
    # onboarding create is keyed by the signed-in user, not a random id
    assert client.post('/api/onboarding').json()['buyer_id'] == OTHER.id
    assert client.get(f'/api/onboarding/{OTHER.id}').status_code == 200
    assert client.post('/api/parties', json={'buyer_id': OTHER.id, 'text': TEXT}).status_code == 201
    assert client.get('/api/tasks', params={'buyer_id': OTHER.id}).status_code == 200
    assert len(seen) == 4


def test_other_users_task_403(app):
    client = TestClient(app)
    task = client.post('/api/tasks', json={'buyer_id': DEMO_BUYER_ID, 'text': TEXT})
    assert task.status_code == 201, task.text
    tid = task.json()['task_id']
    assert client.get(f'/api/tasks/{tid}').status_code == 200
    app.dependency_overrides[current_user] = lambda: OTHER
    for method, path in [('get', f'/api/tasks/{tid}'), ('get', f'/api/tasks/{tid}/timeline'),
                         ('post', f'/api/tasks/{tid}/approval'), ('post', f'/api/tasks/{tid}/execute')]:
        assert getattr(client, method)(path).status_code == 403, path
    assert client.get(f'/api/parties/{tid}').status_code == 403
    assert client.get('/api/tasks', params={'buyer_id': DEMO_BUYER_ID}).status_code == 403
    assert client.post('/api/tasks', json={'buyer_id': DEMO_BUYER_ID, 'text': TEXT}).status_code == 403
    assert client.post('/api/parties', json={'buyer_id': DEMO_BUYER_ID, 'text': TEXT}).status_code == 403
    assert client.get(f'/api/onboarding/{DEMO_BUYER_ID}').status_code == 403
    assert client.put(f'/api/onboarding/{DEMO_BUYER_ID}/steps/taste', json={}).status_code == 403
    # approvals for the party are the owner's too
    req = {'party_id': tid, 'components': [{'scope': 'cake_deal', 'content_hash': 'sha256:' + '0' * 64,
                                            'total_paise': 100}]}
    assert client.post('/api/approvals/requests', json=req).status_code == 403
    app.dependency_overrides.pop(current_user, None)
    made = client.post('/api/approvals/requests', json=req)
    assert made.status_code == 201, made.text
    rid = made.json()['request_id']
    app.dependency_overrides[current_user] = lambda: OTHER
    assert client.get(f'/api/approvals/requests/{rid}').status_code == 403
    assert client.post(f'/api/approvals/requests/{rid}/approve').status_code == 403
    assert client.post(f'/api/approvals/requests/{rid}/reject').status_code == 403


def _hash(tag):
    return 'sha256:' + tag * 64


def test_approval_for_unknown_party_404(app):
    client = TestClient(app)
    comp = {'scope': 'cake_deal', 'content_hash': _hash('0'), 'total_paise': 100}
    assert client.post('/api/approvals/requests', json={'party_id': 'party-nobody-owns', 'components': [comp]}).status_code == 404
    assert client.post('/api/approvals/requests/apr_missing/approve').status_code == 404
    assert client.post('/api/approvals/requests/apr_missing/reject').status_code == 404


def test_demo_reset_only_demo_user(app):
    client = TestClient(app)
    assert client.post('/api/onboarding/demo').status_code == 201
    app.dependency_overrides[current_user] = lambda: OTHER
    assert client.post('/api/onboarding/demo').status_code == 403


LIMITS = {'max_amount': 3000000, 'allowed_rails': ['razorpay'],
          'expires_at': datetime(2099, 1, 1, tzinfo=timezone.utc).isoformat()}


@pytest.fixture
def legacy(db, monkeypatch):
    from marketplace.api import create_app
    seed(db)
    monkeypatch.delenv('SCOUT_OPERATOR', raising=False)
    app = create_app(db=db)
    app.dependency_overrides[current_user] = lambda: OTHER
    with db.tx() as c:
        listing = c.one('SELECT listing_id FROM listings LIMIT 1')['listing_id']
        if c.one('SELECT 1 AS x FROM needs WHERE need_id=?', ('need-a1',)):
            return TestClient(app)
        c.execute('INSERT INTO needs VALUES (?,?,?,?,?)', ('need-a1', DEMO_BUYER_ID, json.dumps({'limits': LIMITS}), '{}', NOW.isoformat()))
        c.execute('INSERT INTO rfqs VALUES (?,?,?,?,?,?)', ('rfq-a1', 'need-a1', NOW.isoformat(), 'SEALED', 1, 1))
        c.execute('INSERT INTO rfq_candidates VALUES (?,?)', ('rfq-a1', listing))
        c.execute('INSERT INTO threads VALUES (?,?,?,?,?,?)', ('thr-a1', 'rfq-a1', listing, 'NEGOTIATING', 0, '{}'))
        c.execute('INSERT INTO deals VALUES (?,?,?,?,?,?,?,?,?,?)',
                  ('deal-a1', 'need-a1', 'thr-a1', listing, 'HELD', 100, 'razorpay', 'INR', NOW.isoformat(), 0))
    return TestClient(app)


def test_legacy_routes_require_owner(legacy):
    c = legacy
    # a deal transition and reads on a deal/rfq/thread/need that belong to the demo buyer
    for method, path in [('post', '/api/deals/deal-a1/confirm'), ('post', '/api/deals/deal-a1/dispute'),
                         ('post', '/api/deals/deal-a1/hold'), ('post', '/api/deals/deal-a1/resolve'),
                         ('get', '/api/deals/deal-a1'), ('get', '/api/rfqs/rfq-a1'),
                         ('get', '/api/rfqs/rfq-a1/threads'), ('post', '/api/rfqs/rfq-a1/unseal'),
                         ('post', '/api/threads/thr-a1/accept'), ('post', '/api/threads/thr-a1/negotiate'),
                         ('get', '/api/needs/need-a1/discovery'), ('post', '/api/needs/need-a1/rfqs')]:
        body = {'action': 'release'} if path.endswith('/resolve') else {}
        kw = {} if method == 'get' else {'json': body}
        assert getattr(c, method)(path, **kw).status_code == 403, path
    # creating on behalf of another buyer id
    need = {'buyer_id': DEMO_BUYER_ID, 'text': 'Samsung phone', 'category_path': 'electronics.phones.smartphones',
            'limits': LIMITS}
    assert c.post('/api/needs', json=need).status_code == 403
    assert c.post('/api/integrated/needs', json={'buyer_id': DEMO_BUYER_ID}).status_code in (403, 422)
    # unknown ids are 404
    for method, path in [('post', '/api/deals/nope/confirm'), ('get', '/api/rfqs/nope'),
                         ('get', '/api/needs/nope/discovery'), ('post', '/api/threads/nope/accept')]:
        kw = {} if method == 'get' else {'json': {}}
        assert getattr(c, method)(path, **kw).status_code == 404, path
    # operator-only sweep and public routes
    assert c.post('/api/deadlines/sweep').status_code == 403
    assert c.get('/api/health').status_code == 200 and c.get('/api/network').status_code == 200
    # a new buyer profile is created for the signed-in user only
    assert c.post('/api/buyers', json={'name': 'X', 'buyer_id': DEMO_BUYER_ID}).status_code in (403, 422)


def test_legacy_owner_can_read(legacy):
    legacy.app.dependency_overrides.pop(current_user, None)
    assert legacy.get('/api/rfqs/rfq-a1').status_code == 200
    assert legacy.get('/api/deals/deal-a1').status_code == 200

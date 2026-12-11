"""A1: the user seam. Real sign-in comes in V0; every user-scoped route already takes CurrentUser."""
from datetime import datetime, timezone

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from marketplace.approvals_api import approvals_router
from marketplace.auth import CurrentUser, current_user, require_owner
from marketplace.db import isolated_database
from marketplace.onboarding import DEMO_BUYER_ID, OnboardingService, seed_demo_user
from marketplace.onboarding_api import onboarding_router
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
    app.dependency_overrides.clear()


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
    app.dependency_overrides.clear()
    made = client.post('/api/approvals/requests', json=req)
    assert made.status_code == 201, made.text
    rid = made.json()['request_id']
    app.dependency_overrides[current_user] = lambda: OTHER
    assert client.get(f'/api/approvals/requests/{rid}').status_code == 403
    assert client.post(f'/api/approvals/requests/{rid}/approve').status_code == 403
    assert client.post(f'/api/approvals/requests/{rid}/reject').status_code == 403

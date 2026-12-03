"""Party planner API against a unique temporary Supabase schema (never the application schema)."""
import json
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from marketplace.db import isolated_database, loads
from marketplace.hcs_mirror import mirror_events
from marketplace.onboarding import DEMO_BUYER_ID, OnboardingService, seed_demo_user
from marketplace.onchain.hcs import SubmitResult
from marketplace.party_api import party_router
from marketplace.party_planner import IST, PartyDraft

DEMO = ("I'm organizing a birthday party for 15 people this Saturday at 7pm in Bangalore. "
        "Budget ₹6,000. Chocolate eggless cake, and some decorations.")
NOW = datetime(2026, 12, 3, 10, 0, tzinfo=IST)


class RecordingClient:
    def __init__(self):
        self.calls = []

    def complete(self, schema, system, data):
        self.calls.append(data)
        return PartyDraft(occasion='birthday', cake_flavour='chocolate', decorations=['balloons', 'banner'])


class FakeHcs:
    def __init__(self):
        self.posted = []

    def submit(self, message):
        self.posted.append(message)
        n = len(self.posted)
        return SubmitResult(n, f'0.0.2@1764800000.{n:09d}', f'1764800000.{n:09d}')

    def find(self, event_id):
        return None


@pytest.fixture(scope='module')
def db():
    with isolated_database() as database:
        seed_demo_user(OnboardingService(database, lambda: NOW))
        yield database


def app_for(db, client=None):
    app = FastAPI()
    app.include_router(party_router(db, clock=lambda: NOW, client=client))
    return TestClient(app)


def test_demo_plan_persisted_with_private_split(db):
    api = app_for(db)
    created = api.post('/api/parties', json={'buyer_id': DEMO_BUYER_ID, 'text': DEMO, 'honoree': 'Riya'})
    assert created.status_code == 201, created.text
    plan = created.json()
    assert plan['planner'] == 'template' and plan['budget_paise'] == 600000
    assert [(l['kind'], l['source_tier']) for l in plan['lines']] == [
        ('cake', 'p2p'), ('decorations', 'quick_commerce'), ('snacks', 'quick_commerce'), ('drinks', 'quick_commerce')]
    assert plan['lines'][0]['constraints']['message'] == 'Happy Birthday Riya'
    assert plan['lines'][0]['constraints']['eggless'] is True
    assert api.get(f"/api/parties/{plan['party_id']}").json() == plan
    with db.tx() as c:
        rows = {r['kind']: loads(r['payload']) for r in
                c.all('SELECT kind, payload FROM events WHERE aggregate_id=?', (plan['party_id'],))}
    assert set(rows) == {'plan.created', 'party.private'}
    public = json.dumps(rows['plan.created'], ensure_ascii=False)
    for private in ('600000', 'budget', 'Riya', 'Happy', 'Bengaluru', 'Bangalore', 'organizing', DEMO_BUYER_ID):
        assert private not in public, private
    assert rows['party.private']['plan']['budget_paise'] == 600000 and rows['party.private']['text'] == DEMO


def test_hcs_mirror_posts_public_plan_only(db):
    hcs, clock = FakeHcs(), iter(NOW + timedelta(seconds=i) for i in range(1000))
    mirror_events(db, hcs, lambda: next(clock), '0.0.999', limit=500)
    kinds = [json.loads(m)['kind'] for m in hcs.posted]
    assert 'plan.created' in kinds and 'party.private' not in kinds
    joined = b''.join(hcs.posted)
    assert b'Riya' not in joined and b'600000' not in joined and b'organizing' not in joined


def test_model_path_gets_sanitised_text(db):
    client = RecordingClient()
    plan = app_for(db, client).post('/api/parties', json={'buyer_id': DEMO_BUYER_ID, 'text': DEMO}).json()
    assert plan['planner'] == 'model' and plan['budget_paise'] == 600000
    (data,) = client.calls
    assert '₹' not in data['request'] and '6,000' not in data['request'] and 'Budget' not in data['request']
    assert not any(ch.isdigit() for ch in data['request'])


def test_errors(db):
    api = app_for(db)
    assert api.post('/api/parties', json={'buyer_id': 'nobody', 'text': DEMO}).status_code == 404
    assert api.get('/api/parties/party-missing').status_code == 404
    past = api.post('/api/parties', json={'buyer_id': DEMO_BUYER_ID, 'text': 'party today at 9am'})
    assert past.status_code == 422 and 'past' in past.json()['detail']
    assert api.post('/api/parties', json={'buyer_id': DEMO_BUYER_ID, 'text': DEMO, 'x': 1}).status_code == 422


def test_mounted_in_create_app(db, monkeypatch):
    monkeypatch.delenv('OLLAMA_MODEL', raising=False)
    from marketplace.api import create_app
    from marketplace.service import Marketplace
    with TestClient(create_app(db=db, service=Marketplace(db))) as api:
        created = api.post('/api/parties', json={'buyer_id': DEMO_BUYER_ID, 'honoree': 'Riya',
                                                 'text': DEMO.replace('this Saturday', 'next Saturday')})
        assert created.status_code == 201 and created.json()['planner'] == 'template'
        assert api.get(f"/api/parties/{created.json()['party_id']}").status_code == 200

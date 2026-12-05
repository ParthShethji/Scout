"""Day 5 onboarding UI routes: post-task preference suggestions, saved-address shortcut, chain links.

Unique temporary Supabase schema, fake Zepto store, fake ERC-8004 verifier, fake mirror, controlled
clock. Tasks are driven through the real /api/tasks routes; suggestions only read task events/deals.
"""
from datetime import datetime, timedelta, timezone

import pytest

pytest.importorskip('cryptography')

from fastapi import FastAPI
from fastapi.testclient import TestClient

from checks.test_d3_onboarding_chain import ACCOUNT, FakeMirror
from checks.test_d4_tasks import fake_quote_fetcher
from marketplace.db import isolated_database, loads
from marketplace.models import ProfileInput
from marketplace.onboarding import (DEMO_BUYER_ID, OnboardingService, apply_step, hard_constraints,
                                    seed_demo_user, task_suggestions)
from marketplace.onboarding_api import onboarding_router
from marketplace.seed import seed
from marketplace.sellers.seed import seed_cake_shops
from marketplace.sellers.verification import fake_verifier
from marketplace.tasks_api import tasks_router
from marketplace.zepto_fake import FakeZeptoStore

START = datetime(2026, 12, 3, 6, 30, tzinfo=timezone.utc)
ABOUT = {'name': 'Asha', 'city': 'Bangalore', 'household_size': 3,
         'dietary': {'vegetarian': False, 'eggless': False, 'allergies': []}}


@pytest.fixture
def env():
    with isolated_database() as db:
        seed(db); seed_cake_shops(db)
        now = [START]
        clock = lambda: now[0]
        service = OnboardingService(db, clock=clock, mirror=FakeMirror(), identity_verifier=None)
        seed_demo_user(service)
        # A buyer who has not said "eggless" or "chocolate" in onboarding yet.
        service.save_step(DEMO_BUYER_ID, 'about_you', ABOUT)
        service.save_step(DEMO_BUYER_ID, 'taste', {'favourite_flavours': ['vanilla'], 'price_sensitivity': 'balanced'})

        def sleep(seconds):
            now[0] += timedelta(seconds=seconds)
        environ = {'SCOUT_ZEPTO_FAKE': '1', 'SCOUT_INR_PER_USDC': '85', 'SCOUT_USDC_DEMO_SCALE': '0.01'}
        app = FastAPI()
        app.include_router(tasks_router(db, clock=clock, env=environ, seller_verifier=fake_verifier({206}),
                                        quote_fetcher=fake_quote_fetcher(clock), sleep=sleep,
                                        fake_store=FakeZeptoStore(), planner_client=None))
        app.include_router(onboarding_router(db, service=service))
        yield dict(db=db, now=now, client=TestClient(app), service=service)


def ok(response, status=200):
    assert response.status_code == status, response.text
    return response.json()


def cake_task(e, text):
    """Creates a task and agrees its cake deal through the task API; returns (task_id, cake line)."""
    client = e['client']
    task = ok(client.post('/api/tasks', json={'buyer_id': DEMO_BUYER_ID, 'text': text}), 201)
    tid, line = task['task_id'], task['groups'][0]['lines'][0]['line_id']
    ok(client.post(f'/api/tasks/{tid}/lines/{line}/source'))
    for _ in range(3):
        e['now'][0] += timedelta(seconds=1)
        ok(client.post(f'/api/tasks/{tid}/lines/{line}/negotiate'))
    neg = ok(client.post(f'/api/tasks/{tid}/lines/{line}/accept'))
    assert neg['deal_id']
    return tid, task['groups'][0]['lines'][0]


def test_suggestions_from_finished_tasks_change_the_next_plan(env):
    e = env
    client = e['client']
    first, _ = cake_task(e, 'Birthday party on Saturday for 10 guests with an eggless chocolate cake')
    one = ok(client.get(f'/api/onboarding/{DEMO_BUYER_ID}/suggestions', params={'task_id': first}))
    # Chocolate was chosen once: only the dietary rule is suggested.
    assert one['answered'] is False and [s['id'] for s in one['suggestions']] == ['dietary:eggless']
    assert one['suggestions'][0]['message'] == 'This cake was eggless'

    second, _ = cake_task(e, 'Anniversary party on Sunday for 8 guests with an eggless chocolate cake')
    two = ok(client.get(f'/api/onboarding/{DEMO_BUYER_ID}/suggestions', params={'task_id': second}))
    by_id = {s['id']: s for s in two['suggestions']}
    assert set(by_id) == {'flavour:chocolate', 'dietary:eggless'}
    assert by_id['flavour:chocolate']['message'] == 'You chose chocolate twice'
    assert len(by_id['flavour:chocolate']['evidence']) == 2

    # Values are never taken from the client: unknown IDs are refused and nothing is saved.
    bad = client.post(f'/api/onboarding/{DEMO_BUYER_ID}/suggestions',
                      json={'task_id': second, 'ids': ['flavour:black forest'], 'save': True})
    assert bad.status_code == 409
    saved = ok(client.post(f'/api/onboarding/{DEMO_BUYER_ID}/suggestions',
                           json={'task_id': second, 'ids': list(by_id), 'save': True}))
    assert saved['answered'] is True and set(saved['saved']) == set(by_id)
    state = saved['state']
    assert state['hard_constraints']['dietary'] == ['eggless']
    taste = next(s for s in state['steps'] if s['step'] == 'taste')['data']
    assert taste['favourite_flavours'] == ['chocolate', 'vanilla'] and state['preferences']['flavour'] == 'chocolate'
    about = next(s for s in state['steps'] if s['step'] == 'about_you')['data']
    assert about['dietary']['eggless'] is True

    # Answered once: the card does not come back, and a second answer is refused.
    again = ok(client.get(f'/api/onboarding/{DEMO_BUYER_ID}/suggestions', params={'task_id': second}))
    assert again == {'task_id': second, 'answered': True, 'suggestions': []}
    assert client.post(f'/api/onboarding/{DEMO_BUYER_ID}/suggestions',
                       json={'task_id': second, 'ids': [], 'save': False}).status_code == 409
    # The first task's eggless suggestion is now already in the profile.
    assert ok(client.get(f'/api/onboarding/{DEMO_BUYER_ID}/suggestions', params={'task_id': first}))['suggestions'] == []
    declined = ok(client.post(f'/api/onboarding/{DEMO_BUYER_ID}/suggestions',
                              json={'task_id': first, 'ids': [], 'save': False}))
    assert declined['saved'] == []

    # The planner now adds both on its own: no flavour or "eggless" in this request.
    third = ok(client.post('/api/tasks', json={'buyer_id': DEMO_BUYER_ID,
                                                'text': 'Birthday party on Friday for 6 guests'}), 201)
    cake = third['groups'][0]['lines'][0]
    assert 'chocolate' in cake['title'] and cake['title'].endswith('· eggless')

    with e['db'].tx() as c:
        events = c.all('SELECT kind, payload FROM events WHERE aggregate_id=? AND kind=? ORDER BY created_at',
                       (DEMO_BUYER_ID, 'onboarding.suggestions_answered'))
    assert [loads(r['payload']) for r in events] == [{'saved': 2}, {'saved': 0}]
    assert 'chocolate' not in str(events) and 'eggless' not in str(events)


def test_suggestions_are_scoped_to_the_buyer_and_task(env):
    client, service = env['client'], env['service']
    tid, _ = cake_task(env, 'Birthday party on Saturday for 10 guests with an eggless chocolate cake')
    other = service.create()['buyer_id']
    assert client.get(f'/api/onboarding/{other}/suggestions', params={'task_id': tid}).status_code == 404
    assert client.get(f'/api/onboarding/{DEMO_BUYER_ID}/suggestions', params={'task_id': 'party-nope'}).status_code == 404
    assert client.get(f'/api/onboarding/{DEMO_BUYER_ID}/suggestions').status_code == 422
    assert client.post(f'/api/onboarding/{DEMO_BUYER_ID}/suggestions',
                       json={'task_id': tid, 'ids': [], 'save': 'yes', 'extra': 1}).status_code == 422


def test_confirmed_dietary_rule_without_step_one_is_superseded_by_it():
    now = START
    profile = ProfileInput().model_dump()
    profile['onboarding'] = {'version': 1, 'steps': {}, 'confirmed_suggestions': [
        {'attribute': 'dietary', 'value': 'eggless', 'evidence': ['d1'], 'confirmed_at': now.isoformat()}]}
    assert hard_constraints(profile)['dietary'] == ['eggless']
    # Saving step 1 makes it the single source of truth (here: the buyer unticked eggless).
    profile = apply_step(profile, 'about_you', ABOUT, now)
    assert hard_constraints(profile)['dietary'] == []
    assert profile['onboarding']['confirmed_suggestions'][0]['superseded_at'] == now.isoformat()
    # And a rule already in the profile is never suggested again.
    profile = apply_step(profile, 'about_you', {**ABOUT, 'dietary': {**ABOUT['dietary'], 'eggless': True}}, now)
    picks = [{'task_id': 't', 'deal_id': 'd', 'attributes': {'flavour': 'vanilla'}, 'dietary': ['eggless']}]
    assert task_suggestions(profile, picks, 't') == []


def test_use_saved_basket_address_and_chain_links():
    connections = {'zepto': {'status': 'reviewed', 'connection_id': 'conn-z', 'delivery': {'address_id': 'addr_9'}},
                   'instamart': {'status': 'disconnected'}}
    with isolated_database() as db:
        service = OnboardingService(db, lambda: START, mirror=FakeMirror(), identity_verifier=None,
                                    connections=lambda owner: connections)
        app = FastAPI(); app.include_router(onboarding_router(db, service=service))
        client = TestClient(app)
        buyer = service.create()['buyer_id']
        url = f'/api/onboarding/{buyer}/delivery/use-saved'
        assert client.post(url, json={'providers': ['zepto']}).status_code == 409  # not linked yet
        service.link_basket(buyer, 'owner-1')
        assert client.post(url, json={'providers': ['instamart']}).status_code == 409
        assert client.post(url, json={'providers': ['amazon']}).status_code == 409
        assert client.post(url, json={'providers': 'zepto'}).status_code == 422
        state = ok(client.post(url, json={'providers': ['zepto']}))
        delivery = next(s for s in state['steps'] if s['step'] == 'delivery')
        assert delivery['status'] == 'complete' and delivery['data']['zepto_address_ref'] == 'addr_9'
        assert state['delivery']['providers']['zepto']['address_ref_current'] is True

        links = state['links']
        assert links['wallet_account'] is None and links['identity_registry'].startswith('https://hashscan.io/testnet/')
        state = ok(client.put(f'/api/onboarding/{buyer}/steps/wallet', json={'hedera_account_id': ACCOUNT}))
        assert state['links']['wallet_account'] == f'https://hashscan.io/testnet/account/{ACCOUNT}'

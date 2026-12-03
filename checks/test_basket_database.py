"""Explicitly opt-in cloud tests, confined to a newly-created temporary schema."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import os

import pytest

from commerce.discovery.contracts import LineRequest, now
from commerce.discovery.coordinator import Coordinator
from marketplace.basket_repository import PostgresBasketRepository
from marketplace.basket_service import BasketService, Conflict
from marketplace.basket_p2p import MarketplaceProvider
from marketplace.basket_p2p_handoff import prepare_p2p
from marketplace.basket_buying import buying
from marketplace.db import isolated_database
from marketplace.seed import seed
from marketplace.service import Marketplace

pytestmark = pytest.mark.skipif(os.environ.get('RUN_BASKET_DB_TESTS') != '1', reason='Explicit isolated database opt-in required')


@pytest.fixture(scope='module')
def db():
    with isolated_database() as database:
        seed(database)
        yield database


def service(db, clock=now):
    return BasketService(PostgresBasketRepository(db), Coordinator([MarketplaceProvider(db)]), clock=clock)


def test_persistence_concurrent_commands_and_append_only(db):
    svc = service(db)
    def add(_):
        return service(db).add('db-concurrency', 'same-key', 0, [LineRequest(text='phone')])
    with ThreadPoolExecutor(max_workers=4) as pool:
        outcomes = list(pool.map(add, range(4)))
    assert all(o == outcomes[0] for o in outcomes)
    saved = svc.read('db-concurrency')
    assert len(saved['lines']) == 1 and saved['revision'] == 1
    assert not svc.read('other-owner')['lines']
    with pytest.raises(Conflict):
        svc.set_budget('db-concurrency', 'stale-key', 0, 10000)
    with pytest.raises(Exception, match='append.only|immutable',):
        with db.connect() as c:
            c.execute('UPDATE basket_events SET kind=%s WHERE basket_id=%s', ('tampered', saved['basket_id']))


def test_exact_selection_to_mock_purchase_and_owner_isolation(db):
    clock = [now()]
    svc = service(db, lambda: clock[0])
    owner = 'db-basket-buyer'
    request = LineRequest(text='phone', location='Mumbai', sources={'tiers':['p2p']})
    added = svc.add(owner, 'add', 0, [request]); line_id = added['line_ids'][0]
    with db.connect() as c:
        row = c.execute("SELECT listing_id FROM listings WHERE stock>0 AND category='electronics.phones.smartphones'::ltree ORDER BY price LIMIT 1").fetchone()
    provider = MarketplaceProvider(db)
    offers = asyncio.run(provider.search(owner, request.public()))
    offer = next(o for o in offers if o.product_id == row['listing_id'])
    from commerce.discovery.eligibility import evaluate
    candidate = evaluate(request, offer, relevance=1)
    svc.repository.mutate(owner, lambda b: b['lines'][line_id].update(candidates=[candidate.model_dump(mode='json')]))
    selected = svc.select(owner, 'select', 1, line_id, [{'snapshot_id':offer.snapshot_id,'quantity':1}])
    limits = dict(max_amount=10000000, allowed_rails=['razorpay','crypto'], expires_at=clock[0]+timedelta(hours=1))
    prepared = prepare_p2p(svc, owner, 'prepare', selected['revision'], line_id, limits)
    assert prepare_p2p(svc, owner, 'prepare', selected['revision'], line_id, limits) == prepared
    with pytest.raises(KeyError):
        buying(svc, 'another-owner', line_id)
    result = buying(svc, owner, line_id, key='rfq', revision=prepared['revision'], action='request_quotes')
    assert buying(svc, owner, line_id, key='rfq', revision=prepared['revision'], action='request_quotes') == result
    with db.connect() as c:
        invited = c.execute('SELECT listing_id FROM rfq_candidates WHERE rfq_id=%s', (result['rfq']['rfq_id'],)).fetchall()
    assert [r['listing_id'] for r in invited] == [offer.product_id]
    market = Marketplace(db, clock=lambda: clock[0])
    market.mock_quotes(result['rfq']['rfq_id'])
    assert not buying(svc, owner, line_id)['rfq']['quotes']
    clock[0] += timedelta(seconds=16)
    result = buying(svc, owner, line_id, key='open', revision=result['revision'], action='open_quotes')
    assert len(result['threads']) == 1
    thread = result['threads'][0]['thread_id']
    result = buying(svc, owner, line_id, key='negotiate', revision=result['revision'], action='negotiate', thread_id=thread)
    repeated = buying(svc, owner, line_id, key='negotiate', revision=result['revision']-1, action='negotiate', thread_id=thread)
    assert repeated == result and result['threads'][0]['turns'] == 1
    result = buying(svc, owner, line_id, key='accept', revision=result['revision'], action='accept', thread_id=thread)
    assert result['deal']['state'] == 'AGREED'
    result = buying(svc, owner, line_id, key='hold', revision=result['revision'], action='hold')
    assert result['deal']['state'] == 'HELD'
    result = buying(svc, owner, line_id, key='confirm', revision=result['revision'], action='confirm')
    assert result['deal']['state'] == 'RELEASED'
    assert result['test_mode'] is True


def test_api_buying_cannot_cross_owner_boundary(db):
    import hashlib
    from fastapi.testclient import TestClient
    from marketplace.basket_api import create_app
    from marketplace.basket_auth import TokenOwners
    app = create_app(repository=PostgresBasketRepository(db), providers=[MarketplaceProvider(db)], run_worker=False,
        auth=TokenOwners({hashlib.sha256(b'owner-a').hexdigest():'api-owner-a', hashlib.sha256(b'owner-b').hexdigest():'api-owner-b'}))
    svc=app.state.basket_service
    # An authorization record alone is not enough: the need's canonical owner is checked too.
    from marketplace.models import NeedInput
    need = Marketplace(db).create_need(NeedInput(text='Samsung phone', city='Mumbai',
        limits={'max_amount':10000000,'allowed_rails':['razorpay'], 'expires_at':now()+timedelta(hours=1)}))
    svc.repository.mutate('api-owner-b', lambda b:b.update(p2p_authorizations={'foreign-line':{'need_id':need['need_id']}}))
    with TestClient(app) as client:
        assert client.get('/api/basket/lines/foreign-line/buying').status_code == 401
        assert client.get('/api/basket/lines/foreign-line/buying',headers={'Authorization':'Bearer owner-a'}).status_code == 404
        assert client.get('/api/basket/lines/foreign-line/buying',headers={'Authorization':'Bearer owner-b'}).status_code == 404
        assert client.post('/api/basket/lines/foreign-line/buying',headers={'Authorization':'Bearer owner-b','Idempotency-Key':'foreign'},json={'revision':0,'action':'confirm'}).status_code == 404


def test_oauth_state_lookup_is_provider_scoped(db):
    repo = PostgresBasketRepository(db)
    repo.mutate('oauth-owner', lambda b: b.setdefault('provider_connections', {}).update(
        zepto={'state_hash': 'zepto-state'}, instamart={'state_hash': 'instamart-state'}))
    assert repo.connection_owner('zepto-state') == 'oauth-owner'
    assert repo.connection_owner('instamart-state', 'instamart') == 'oauth-owner'
    assert repo.connection_owner('instamart-state', 'zepto') is None
    assert repo.connection_owner('zepto-state', "instamart' OR TRUE --") is None

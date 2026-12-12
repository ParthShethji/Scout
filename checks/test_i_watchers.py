"""I2: watchers. Price-drop and restock alerts that become tasks needing the user's approval. Offline, on fakes."""
import threading
from datetime import timedelta

import pytest

pytest.importorskip('cryptography')

from fastapi import FastAPI
from fastapi.testclient import TestClient

from checks.test_i_task_flow import BUYER, CUSTOMER, START, give_credits, meter_counts, world  # noqa: F401
from marketplace.auth import CurrentUser, current_user
from marketplace.core.contracts import CartItem
from marketplace.payments.billing import StripeUsageMeter, credit_balance
from marketplace.watchers import WatchError, WatchService, start_scheduler
from marketplace.watchers_api import watchers_router

TICK = timedelta(minutes=10)


def service(w, **kw):
    return WatchService(w.db, {'instamart': w.instamart}, StripeUsageMeter(w.db, w.fake), lambda: w.now[0],
                        tasks=kw.pop('tasks', w.service()), **kw)


def stock(w, phrase, price, *, sku='im-sku', title=None):
    w.instamart.catalog[phrase] = [] if price is None else [(sku, 'im-spin', title or phrase, price)]


def alert_keys(w):
    return sorted(c[2]['identifier'] for c in w.fake.calls_for('meter_events') if c[2]['event_name'] == 'consumer_alert')


def test_price_drop_creates_task_needing_approval(world):
    w = world
    give_credits(w.db)
    stock(w, 'ghee', 70000)
    svc = service(w)
    watch = svc.create(BUYER, 'ghee', 'instamart', 60000, False)
    assert svc.check_due(w.now[0]) == []  # 700 is above the 600 target
    w.now[0] += TICK
    stock(w, 'ghee', 55000)
    hits = svc.check_due(w.now[0])
    assert [h['watch_id'] for h in hits] == [watch['watch_id']] and hits[0]['reason'] == 'price_drop'
    task = w.service().view(hits[0]['task_id'])  # a normal v2 task, owned by the user
    assert task['buyer_id'] == BUYER and task['approval'] is None and task['stage'] != 'done'
    assert w.fake.calls_for('payment_intents') == []  # nothing is paid without the user's approval
    assert svc.get(watch['watch_id'])['status'] == 'hit'
    w.now[0] += TICK
    assert svc.check_due(w.now[0]) == []  # a hit stops the watch


def test_task_text_never_carries_the_target_price(world):
    w = world
    give_credits(w.db)
    stock(w, 'ghee', 50000)
    seen = []
    tasks = type('T', (), {'create': lambda self, buyer, text, origin=None: seen.append(text) or {'task_id': 't-1'}})()
    service(w, tasks=tasks).create(BUYER, 'ghee', 'instamart', 61234, False)
    service(w, tasks=tasks).check_due(w.now[0])
    assert len(seen) == 1 and 'ghee' in seen[0] and '612' not in seen[0]


def task_count(w):
    with w.db.tx() as c:
        return c.one("SELECT count(*) AS n FROM events WHERE kind='task.planned'")['n']


def test_crash_between_task_and_hit_creates_one_task(world):
    w = world
    give_credits(w.db)
    stock(w, 'ghee', 50000)
    svc = service(w)
    watch = svc.create(BUYER, 'ghee', 'instamart', 60000, False)
    real, calls = svc._finish_hit, []

    def crash(*a, **k):
        calls.append(1)
        raise RuntimeError('crash after the task was created')
    svc._finish_hit = crash
    assert svc.check_due(w.now[0]) == [] and task_count(w) == 1 and calls
    assert svc.get(watch['watch_id'])['status'] == 'hit_pending'
    svc._finish_hit = real
    w.now[0] += TICK
    hits = svc.check_due(w.now[0])
    assert len(hits) == 1 and task_count(w) == 1  # the resume reused the task
    assert svc.get(watch['watch_id'])['status'] == 'hit' and len(alert_keys(w)) == 1  # and did not meter again
    w.now[0] += TICK
    assert svc.check_due(w.now[0]) == [] and task_count(w) == 1


def test_stop_during_hit_pending_creates_no_task(world):
    w = world
    give_credits(w.db)
    stock(w, 'ghee', 50000)
    flaky = type('T', (), {'create': lambda self, buyer, text, origin=None: (_ for _ in ()).throw(RuntimeError('down'))})()
    svc = service(w, tasks=flaky)
    watch = svc.create(BUYER, 'ghee', 'instamart', 60000, False)
    assert svc.check_due(w.now[0]) == []
    assert svc.get(watch['watch_id'])['status'] == 'hit_pending'
    assert svc.stop(watch['watch_id'], owner=BUYER)['status'] == 'stopped'
    svc.tasks = w.service()
    w.now[0] += TICK
    assert svc.check_due(w.now[0]) == [] and task_count(w) == 0
    assert svc.get(watch['watch_id'])['status'] == 'stopped'


def test_task_create_failure_not_rebilled(world):
    w = world
    give_credits(w.db)
    stock(w, 'ghee', 50000)
    attempts = []

    def fail(self, buyer, text, origin=None):
        attempts.append(origin)
        raise RuntimeError('planner down')
    svc = service(w, tasks=type('T', (), {'create': fail})())
    watch = svc.create(BUYER, 'ghee', 'instamart', 60000, False)
    wid = watch['watch_id']
    for _ in range(3):
        svc.check_due(w.now[0])
        w.now[0] += TICK
    assert len(attempts) == 3 and set(attempts) == {f'watch:{wid}:hit:1'}
    assert alert_keys(w) == [f'watch:{wid}:check:1'] and len(w.instamart.searches) == 1
    assert svc.get(wid)['status'] == 'error'
    with w.db.tx() as c:
        assert c.one("SELECT count(*) AS n FROM events WHERE aggregate_id=? AND kind='watch.note'", (wid,))['n'] == 1
    svc.check_due(w.now[0])
    assert len(attempts) == 3  # an errored watch is done


def test_restock_hit(world):
    w = world
    give_credits(w.db)
    stock(w, 'butter', None)
    svc = service(w)
    svc.create(BUYER, 'butter', 'instamart', None, True)
    assert svc.check_due(w.now[0]) == []  # out of stock: nothing yet
    w.now[0] += TICK
    assert svc.check_due(w.now[0]) == []  # still out
    w.now[0] += TICK
    stock(w, 'butter', 30000, sku='im-butter')
    hits = svc.check_due(w.now[0])
    assert len(hits) == 1 and hits[0]['reason'] == 'restock' and hits[0]['task_id']


def test_in_stock_from_the_start_is_not_a_restock(world):
    w = world
    give_credits(w.db)
    stock(w, 'butter', 30000)
    svc = service(w)
    svc.create(BUYER, 'butter', 'instamart', None, True)
    assert svc.check_due(w.now[0]) == []
    w.now[0] += TICK
    assert svc.check_due(w.now[0]) == []


def test_each_check_metered_once(world):
    w = world
    give_credits(w.db)
    stock(w, 'ghee', 90000)
    svc = service(w)
    watch = svc.create(BUYER, 'ghee', 'instamart', 10000, False)
    wid = watch['watch_id']
    svc.check_due(w.now[0])
    svc.check_due(w.now[0])  # an overlapping tick: not due again, claims nothing
    assert alert_keys(w) == [f'watch:{wid}:check:1']
    w.now[0] += TICK
    svc.check_due(w.now[0])
    assert alert_keys(w) == [f'watch:{wid}:check:1', f'watch:{wid}:check:2']
    assert meter_counts(w.fake)['consumer_alert'] == 2


def test_overlapping_ticks_check_once(world):
    w = world
    give_credits(w.db)
    stock(w, 'ghee', 90000)
    first, second = service(w), service(w)
    first.create(BUYER, 'ghee', 'instamart', 10000, False)
    ticks = [threading.Thread(target=s.check_due, args=(w.now[0],)) for s in (first, second)]
    [t.start() for t in ticks]
    [t.join() for t in ticks]
    assert len(alert_keys(w)) == 1 and len(w.instamart.searches) == 1


def test_no_credits_pauses_watch(world):
    w = world  # no credits granted
    stock(w, 'ghee', 10000)
    svc = service(w)
    watch = svc.create(BUYER, 'ghee', 'instamart', 60000, False)
    assert svc.check_due(w.now[0]) == []
    assert w.instamart.searches == []  # credits are checked before the provider call
    assert svc.get(watch['watch_id'])['status'] == 'paused_no_credits'
    assert w.fake.calls_for('meter_events') == []
    give_credits(w.db)  # topping up resumes it
    w.now[0] += TICK
    hits = svc.check_due(w.now[0])
    assert len(hits) == 1 and credit_balance(BUYER, db=w.db) == 499


def test_provider_error_keeps_watching_without_charge(world):
    w = world
    give_credits(w.db)
    svc = service(w)
    watch = svc.create(BUYER, 'ghee', 'instamart', 60000, False)

    async def boom(owner, phrase, limit=10):
        raise __import__('marketplace.core.contracts', fromlist=['x']).ProviderError('reconnect_required')
    w.instamart.search = boom
    assert svc.check_due(w.now[0]) == []
    assert svc.get(watch['watch_id'])['status'] == 'watching' and alert_keys(w) == []


def test_stop_and_ownership(world):
    w = world
    give_credits(w.db)
    svc = service(w)
    watch = svc.create(BUYER, 'ghee', 'instamart', 60000, False)
    with pytest.raises(WatchError):
        svc.stop(watch['watch_id'], owner='someone-else')
    svc.stop(watch['watch_id'], owner=BUYER)
    assert svc.get(watch['watch_id'])['status'] == 'stopped'
    assert svc.check_due(w.now[0]) == [] and w.instamart.searches == []


def test_create_validation(world):
    svc = service(world)
    for args in [('', 'instamart', 100, False), ('ghee', 'nowhere', 100, False), ('ghee', 'instamart', None, False),
                 ('ghee', 'instamart', -5, False)]:
        with pytest.raises(WatchError):
            svc.create(BUYER, *args)


def test_routes_are_owner_scoped(world):
    w = world
    svc = service(w)
    app = FastAPI()
    app.include_router(watchers_router(w.db, service=svc))
    me = TestClient(app)
    created = me.post('/api/watches', json={'phrase': 'ghee', 'provider': 'instamart', 'target_price_paise': 60000,
                                            'restock': False})
    assert created.status_code == 200, created.text
    body = created.json()
    assert body['status'] == 'watching' and body['target_price_paise'] == 60000 and body['last_checked_at']
    assert [x['watch_id'] for x in me.get('/api/watches').json()] == [body['watch_id']]
    assert me.post('/api/watches', json={'phrase': 'x', 'provider': 'nowhere', 'restock': True}).status_code == 422
    app.dependency_overrides[current_user] = lambda: CurrentUser(id='other', email='o@x.test')
    assert me.get('/api/watches').json() == []
    assert me.delete(f"/api/watches/{body['watch_id']}").status_code == 404
    app.dependency_overrides.clear()
    assert me.delete(f"/api/watches/{body['watch_id']}").json() == {'ok': True}
    assert me.get('/api/watches').json()[0]['status'] == 'stopped'


def test_scheduler_is_gated_under_pytest():
    assert start_scheduler(object(), env={'SCOUT_WATCH_INTERVAL_SECONDS': '1'}) is None

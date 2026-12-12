import hashlib
import hmac
import json
import os
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from checks._fake_stripe import FakeStripe
from marketplace.payments.stripe_client import stripe_client

SECRET = 'whsec_test_secret'
EVENTS = ['consumer_search', 'consumer_negotiation', 'consumer_alert', 'business_reach', 'deal_closed']


@pytest.fixture
def env():
    from marketplace.db import isolated_database
    if not os.environ.get('DATABASE_URL'):
        pytest.skip('needs DATABASE_URL')
    with isolated_database() as db:
        with db.tx() as conn:
            conn.execute('INSERT INTO buyer_agents(buyer_id,name,taste_profile,stripe_customer_id) VALUES(?,?,?::jsonb,?)',
                         ('b1', 'Buyer', '{}', 'cus_1'))
            conn.execute('INSERT INTO buyer_agents(buyer_id,name,taste_profile) VALUES(?,?,?::jsonb)', ('b2', 'NoCus', '{}'))
        yield db, FakeStripe()


def _sign(payload: bytes, secret=SECRET):
    t = str(int(time.time()))
    sig = hmac.new(secret.encode(), f'{t}.'.encode() + payload, hashlib.sha256).hexdigest()
    return f't={t},v1={sig}'


def _client(db):
    from marketplace.payments.webhooks import webhook_router
    app = FastAPI()
    app.include_router(webhook_router(db, secret=SECRET))
    return TestClient(app)


def _post(c, event, sign=True):
    body = json.dumps(event).encode()
    headers = {'stripe-signature': _sign(body)} if sign else {}
    return c.post('/api/stripe/webhook', content=body, headers=headers)


def _checkout_event(eid='evt_1', pack='starter', customer='cus_1', mode='payment', paid='paid', session='cs_1',
                    env_tag=None, meta_customer=None, amount=None):
    from marketplace.payments.billing import CREDIT_PACKS
    from marketplace.payments.stripe_client import SCOUT_ENV
    return {'id': eid, 'object': 'event', 'type': 'checkout.session.completed',
            'data': {'object': {'id': session, 'object': 'checkout.session', 'customer': customer, 'mode': mode,
                                'payment_status': paid,
                                'amount_total': amount if amount is not None else CREDIT_PACKS.get(pack, {'cents': 0})['cents'],
                                'metadata': {'pack': pack, 'customer_id': meta_customer or customer,
                                             'scout_env': env_tag or SCOUT_ENV}}}}


def _bootstrap(fake):
    import importlib.util
    spec = importlib.util.spec_from_file_location('bootstrap_billing', 'scripts/stripe/bootstrap_billing.py')
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.bootstrap(fake)


def test_meter_event_idempotent(env):
    from marketplace.payments.billing import StripeUsageMeter
    db, fake = env
    m = StripeUsageMeter(db, fake)
    for _ in range(2):
        m.record(stripe_customer_id='cus_1', event='consumer_search', idempotency_key='k1')
    calls = fake.calls_for('meter_events')
    assert len(calls) == 1
    _, _, params, _ = calls[0]
    assert params['event_name'] == 'consumer_search'
    assert params['payload'] == {'stripe_customer_id': 'cus_1', 'value': '1'}
    assert params['identifier'] == 'k1'


def test_unknown_event_name_rejected(env):
    from marketplace.payments.billing import StripeUsageMeter
    db, fake = env
    with pytest.raises(ValueError):
        StripeUsageMeter(db, fake).record(stripe_customer_id='cus_1', event='bogus', idempotency_key='k')
    assert not fake.calls


def test_meter_failure_never_raises(env):
    from marketplace.payments.billing import StripeUsageMeter
    db, fake = env

    def boom(*a, **k):
        raise RuntimeError('stripe down')
    fake.v1.billing.meter_events.create = boom
    StripeUsageMeter(db, fake).record(stripe_customer_id='cus_1', event='consumer_search', idempotency_key='k')


def test_usage_debits_credit_balance(env):
    from marketplace.payments.billing import StripeUsageMeter, credit_balance
    db, fake = env
    m = StripeUsageMeter(db, fake)
    db_ev = _post(_client(db), _checkout_event())
    assert db_ev.status_code == 200 and credit_balance('cus_1', db=db) == 500
    m.record(stripe_customer_id='cus_1', event='consumer_negotiation', idempotency_key='a')
    m.record(stripe_customer_id='cus_1', event='consumer_search', idempotency_key='b')
    m.record(stripe_customer_id='cus_1', event='consumer_search', idempotency_key='b')
    m.record(stripe_customer_id='cus_1', event='deal_closed', idempotency_key='c')
    assert credit_balance('cus_1', db=db) == 500 - 5 - 1
    assert credit_balance('b1', db=db) == 494  # buyer id resolves to the customer


def test_webhook_bad_signature_400(env):
    db, _ = env
    c = _client(db)
    assert _post(c, _checkout_event(), sign=False).status_code == 400
    body = json.dumps(_checkout_event()).encode()
    assert c.post('/api/stripe/webhook', content=body, headers={'stripe-signature': _sign(body, 'whsec_other')}).status_code == 400
    from marketplace.payments.billing import credit_balance
    assert credit_balance('cus_1', db=db) == 0


def test_webhook_appends_timeline_event_once(env):
    db, _ = env
    c = _client(db)
    for _ in range(2):
        assert _post(c, _checkout_event('evt_9')).status_code == 200
    with db.tx() as conn:
        rows = conn.all("SELECT * FROM events WHERE kind='stripe.checkout.session.completed'")
    assert len(rows) == 1
    from marketplace.payments.billing import credit_balance
    assert credit_balance('cus_1', db=db) == 500  # replay granted nothing twice


def test_credits_granted_only_when_paid_and_known_pack(env):
    from marketplace.payments.billing import credit_balance
    db, _ = env
    c = _client(db)
    _post(c, _checkout_event('e1', paid='unpaid', session='cs_a'))
    _post(c, _checkout_event('e2', mode='subscription', session='cs_b'))
    _post(c, _checkout_event('e3', pack='mega', session='cs_c'))
    assert credit_balance('cus_1', db=db) == 0
    _post(c, _checkout_event('e4', pack='pro', session='cs_d'))
    assert credit_balance('cus_1', db=db) == 2500


def test_unknown_event_type_ignored(env):
    db, _ = env
    r = _post(_client(db), {'id': 'evt_x', 'object': 'event', 'type': 'customer.created', 'data': {'object': {}}})
    assert r.status_code == 200
    with db.tx() as conn:
        assert conn.all("SELECT 1 FROM events WHERE kind LIKE 'stripe.%%'") == []


def test_buy_credits_and_subscribe(env):
    from marketplace.payments.billing import buy_credits, subscribe
    db, fake = env
    url = buy_credits('cus_1', 'starter', client=fake)
    assert url.startswith('https://checkout.stripe.test/')
    p = fake.calls_for('sessions')[0][2]
    assert p['mode'] == 'payment' and p['customer'] == 'cus_1'
    assert p['metadata']['pack'] == 'starter' and p['metadata']['scout_env'] and p['metadata']['task_id'] == 'S4'
    assert p['line_items'][0]['price_data']['unit_amount'] == 500
    pro = buy_credits('cus_1', 'pro', client=fake)
    assert fake.calls_for('sessions')[1][2]['line_items'][0]['price_data']['unit_amount'] == 2000
    with pytest.raises(ValueError):
        buy_credits('cus_1', 'mega', client=fake)
    with pytest.raises(ValueError, match='billing not bootstrapped'):
        subscribe('cus_1', 'plus', client=fake)
    _bootstrap(fake)
    subscribe('cus_1', 'plus', client=fake)
    s = fake.calls_for('sessions')[2][2]
    assert s['mode'] == 'subscription' and s['line_items'][0]['price_data']['unit_amount'] == 900
    assert len(s['line_items']) == 2
    assert pro


def test_payment_setup(env):
    from marketplace.payments.billing import StripePaymentSetup
    db, fake = env
    ps = StripePaymentSetup(db, fake)
    assert ps.ensure_customer('b1', 'x@y.z') == 'cus_1'
    assert not fake.calls
    a = ps.ensure_customer('b2', 'x@y.z')
    b = ps.ensure_customer('b2', 'x@y.z')
    assert a == b and a.startswith('cus_') and len(fake.calls_for('customers')) == 1
    params = fake.calls_for('customers')[0][2]
    assert params['email'] == 'x@y.z' and params['metadata']['buyer_id'] == 'b2' and params['metadata']['scout_env']
    with pytest.raises(ValueError):
        ps.ensure_customer('nobody', 'e@e.e')
    secret = ps.create_setup_intent(a)
    assert 'secret' in secret
    assert fake.calls_for('setup_intents')[0][2]['customer'] == a
    assert fake.calls_for('setup_intents')[0][2]['allowed_payment_method_types'] == ['card']  # payment_method_types is retired


def test_billing_routes(env):
    from marketplace.payments.billing import billing_router
    db, fake = env
    app = FastAPI()
    app.include_router(billing_router(db, fake))
    c = TestClient(app)
    r = c.post('/api/billing/credits/checkout', json={'buyer_id': 'b1', 'pack': 'starter'})
    assert r.status_code == 200 and r.json()['url'].startswith('https://')
    assert c.post('/api/billing/credits/checkout', json={'buyer_id': 'b1', 'pack': 'mega'}).status_code == 422
    assert c.get('/api/billing/balance', params={'buyer_id': 'b1'}).json() == {'credits': 0}


def test_bootstrap_is_idempotent():
    import importlib.util
    spec = importlib.util.spec_from_file_location('bootstrap_billing', 'scripts/stripe/bootstrap_billing.py')
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    fake = FakeStripe()
    first = mod.bootstrap(fake)
    n = len(fake.calls_for('meters')) + len(fake.calls_for('prices'))
    second = mod.bootstrap(fake)
    assert first == second
    assert len(fake.calls_for('meters')) + len(fake.calls_for('prices')) == n
    assert {m['event_name'] for m in fake.v1.billing.meters.objs.values()} == set(EVENTS)
    assert set(first['prices']) >= {'credits_starter', 'credits_pro', 'plus_monthly', 'plus_overage'}
    for p in fake.v1.prices.objs.values():
        assert p['metadata']['scout_env'] and p['metadata']['task_id'] == 'S4'
    with pytest.raises(RuntimeError):
        mod.main({'STRIPE_SECRET_KEY': 'sk_live_x'})


@pytest.mark.skipif(not (os.environ.get('SCOUT_LIVE_STRIPE') == '1' and os.environ.get('STRIPE_SECRET_KEY')),
                    reason='opt-in: SCOUT_LIVE_STRIPE=1 and STRIPE_SECRET_KEY')
def test_live_sandbox_meter_and_invoice_preview(env):
    import uuid
    from marketplace.payments.billing import StripePaymentSetup, StripeUsageMeter
    db, _ = env
    client = stripe_client()
    cus = StripePaymentSetup(db, client).ensure_customer('b2', 'live@example.com')
    StripeUsageMeter(db, client).record(stripe_customer_id=cus, event='consumer_search', idempotency_key='live-' + uuid.uuid4().hex)
    assert cus.startswith('cus_')


def test_verify_setup(env):
    from marketplace.payments.billing import StripePaymentSetup
    db, fake = env
    ps = StripePaymentSetup(db, fake)
    fake.payment_methods['cus_1'] = None
    assert ps.verify_setup('cus_1') is False
    assert not fake.calls_for('customers', 'update')
    fake.attached_pms['cus_1'] = 'pm_attached'
    assert ps.verify_setup('cus_1') is True
    assert fake.payment_methods['cus_1'] == 'pm_attached'
    # an existing default is left alone
    fake.payment_methods['cus_2'] = 'pm_existing'
    fake.attached_pms['cus_2'] = 'pm_other'
    assert ps.verify_setup('cus_2') is True and fake.payment_methods['cus_2'] == 'pm_existing'
    # a succeeded SetupIntent counts too
    fake.payment_methods['cus_3'] = None
    fake.succeeded_setup['cus_3'] = 'pm_seti'
    assert ps.verify_setup('cus_3') is True and fake.payment_methods['cus_3'] == 'pm_seti'


def test_foreign_customer_session_grants_nothing(env, caplog):
    from marketplace.payments.billing import credit_balance
    db, _ = env
    c = _client(db)
    assert _post(c, _checkout_event('f1', customer='cus_stranger', session='cs_f1')).status_code == 200
    assert _post(c, _checkout_event('f2', meta_customer='cus_other', session='cs_f2')).status_code == 200
    assert _post(c, _checkout_event('f3', amount=1, session='cs_f3')).status_code == 200
    assert credit_balance('cus_stranger', db=db) == 0 and credit_balance('cus_1', db=db) == 0
    assert 'refused credit grant' in caplog.text


def test_wrong_env_grants_nothing(env):
    from marketplace.payments.billing import credit_balance
    db, _ = env
    assert _post(_client(db), _checkout_event('w1', env_tag='other-env')).status_code == 200
    assert credit_balance('cus_1', db=db) == 0


def test_grant_keyed_by_session_id(env):
    from marketplace.payments.billing import credit_balance
    db, _ = env
    c = _client(db)
    _post(c, _checkout_event('g1', session='cs_same'))
    _post(c, _checkout_event('g2', session='cs_same'))  # different event id, same session
    assert credit_balance('cus_1', db=db) == 500


def test_stripe_failure_still_debits_and_retry_resends(env, caplog):
    from marketplace.payments.billing import StripeUsageMeter, credit_balance
    db, fake = env
    _post(_client(db), _checkout_event())
    real = fake.v1.billing.meter_events.create

    def boom(*a, **k):
        raise RuntimeError('stripe down')
    fake.v1.billing.meter_events.create = boom
    m = StripeUsageMeter(db, fake)
    m.record(stripe_customer_id='cus_1', event='consumer_negotiation', idempotency_key='k')
    assert credit_balance('cus_1', db=db) == 495
    assert 'meter_send_failed key=k' in caplog.text
    fake.v1.billing.meter_events.create = real
    m.record(stripe_customer_id='cus_1', event='consumer_negotiation', idempotency_key='k')
    assert credit_balance('cus_1', db=db) == 495 and len(fake.calls_for('meter_events')) == 1


def test_has_credits(env):
    from marketplace.payments.billing import StripeUsageMeter, has_credits
    db, fake = env
    assert has_credits('b1', db=db) is False
    _post(_client(db), _checkout_event())
    assert has_credits('b1', db=db) and has_credits('cus_1', 500, db=db) and not has_credits('b1', 501, db=db)
    StripeUsageMeter(db, fake).record(stripe_customer_id='cus_1', event='consumer_negotiation', idempotency_key='x')
    assert not has_credits('b1', 496, db=db)


def _sub_event(eid, typ, status, customer='cus_1', end=None):
    return {'id': eid, 'object': 'event', 'type': typ,
            'data': {'object': {'id': 'sub_1', 'object': 'subscription', 'customer': customer, 'status': status,
                                'current_period_end': end}}}


def test_plan_entitlement_lifecycle(env):
    from marketplace.payments.billing import StripeUsageMeter, credit_balance, plan_for
    db, fake = env
    c = _client(db)
    assert plan_for('b1', db=db) == 'free'
    sub = _checkout_event('s1', mode='subscription', session='cs_sub', amount=900)
    sub['data']['object']['metadata'] = {'plan': 'plus', 'customer_id': 'cus_1', 'scout_env': 'hackathon-sandbox'}
    assert _post(c, sub).status_code == 200
    assert plan_for('b1', db=db) == 'plus' and plan_for('cus_1', db=db) == 'plus'
    # Plus includes 1,000 searches: searches spend no credits, other actions still do.
    _post(c, _checkout_event('top'))
    m = StripeUsageMeter(db, fake)
    m.record(stripe_customer_id='cus_1', event='consumer_search', idempotency_key='s')
    m.record(stripe_customer_id='cus_1', event='consumer_alert', idempotency_key='a')
    assert credit_balance('cus_1', db=db) == 499
    _post(c, _sub_event('s2', 'customer.subscription.updated', 'past_due', end=4102444800))
    assert plan_for('b1', db=db) == 'free'
    _post(c, _sub_event('s3', 'customer.subscription.updated', 'active', end=4102444800))
    assert plan_for('b1', db=db) == 'plus'
    _post(c, _sub_event('s4', 'customer.subscription.deleted', 'canceled'))
    assert plan_for('b1', db=db) == 'free'


def test_card_billing_details_copied_to_customer(env):
    from marketplace.payments.billing import StripePaymentSetup
    db, fake = env
    ps = StripePaymentSetup(db, fake)
    fake.attached_pms['cus_1'] = 'pm_with_address'
    address = {'line1': '1 MG Road', 'city': 'Bengaluru', 'postal_code': '560001', 'state': 'KA', 'country': 'IN'}
    fake.card_billing['pm_with_address'] = {'name': 'Asha Rao', 'address': address}
    assert ps.verify_setup('cus_1') is True
    assert fake.customer_details['cus_1'] == {'name': 'Asha Rao', 'address': address}
    fake.attached_pms['cus_2'] = 'pm_bare'  # a card without billing details: no name/address update
    ps.verify_setup('cus_2')
    assert 'cus_2' not in fake.customer_details

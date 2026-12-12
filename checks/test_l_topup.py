"""L1: wallet top-ups through Stripe Checkout (sandbox only, fakes only).

The wallet balance is topups (stripe_objects kind 'wallet_topup', written only by the verified checkout webhook)
minus succeeded agent_payments (a refund flips the row to 'refunded', which credits it back).
"""
import hashlib
import hmac
import json
import os
import time
from decimal import Decimal

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from checks._fake_stripe import FakeStripe
from marketplace.payments.stripe_client import SCOUT_ENV

SECRET = 'whsec_test_secret'
RATE = Decimal('85')
PUBLIC_URL = 'https://scout.example.test'


@pytest.fixture
def env():
    from marketplace.db import isolated_database
    if not os.environ.get('DATABASE_URL'):
        pytest.skip('needs DATABASE_URL')
    with isolated_database() as db:
        with db.tx() as conn:
            conn.execute('INSERT INTO buyer_agents(buyer_id,name,taste_profile,stripe_customer_id) VALUES(?,?,?::jsonb,?)',
                         ('b1', 'Buyer', '{}', 'cus_1'))
            conn.execute('INSERT INTO buyer_agents(buyer_id,name,taste_profile,stripe_customer_id) VALUES(?,?,?::jsonb,?)',
                         ('b2', 'Other', '{}', 'cus_2'))
        fake = FakeStripe()
        yield db, fake


def _wallet(db, fake, **kw):
    from marketplace.payments.wallet import StripeAgentWallet
    return StripeAgentWallet(db, fake, inr_per_usd=RATE, **kw)


def _pay(w, approval='ap1', paise=10000, buyer='b1'):
    return w.pay(buyer_id=buyer, approval_id=approval, amount_paise=paise, merchant='Cake Co',
                 merchant_account_id=None, fee_bps=500)


def _balance(db, buyer='b1'):
    from marketplace.payments.topup import wallet_balance
    with db.tx() as conn:
        return wallet_balance(conn, buyer)


def _sign(payload: bytes):
    t = str(int(time.time()))
    sig = hmac.new(SECRET.encode(), f'{t}.'.encode() + payload, hashlib.sha256).hexdigest()
    return f't={t},v1={sig}'


def _client(db):
    from marketplace.payments.webhooks import webhook_router
    app = FastAPI()
    app.include_router(webhook_router(db, secret=SECRET))
    return TestClient(app)


def _post(c, event):
    body = json.dumps(event).encode()
    return c.post('/api/stripe/webhook', content=body, headers={'stripe-signature': _sign(body)})


def _topup_event(eid='evt_t1', session='cs_t1', customer='cus_1', amount=50000, kind='wallet_topup', mode='payment',
                 paid='paid', env_tag=None, meta_customer=None, currency='inr'):
    return {'id': eid, 'object': 'event', 'type': 'checkout.session.completed',
            'data': {'object': {'id': session, 'object': 'checkout.session', 'customer': customer, 'mode': mode,
                                'payment_status': paid, 'amount_total': amount, 'currency': currency,
                                'metadata': {'kind': kind, 'scout_env': env_tag or SCOUT_ENV,
                                             'customer_id': meta_customer or customer, 'task_id': 'wallet-topup'}}}}


def _fund(db, paise, buyer='b1', session='cs_seed'):
    """Credit the wallet the way the webhook does (a verified topup record)."""
    from marketplace.payments.topup import credit_topup
    with db.tx() as conn:
        assert credit_topup(conn, session_id=session, buyer_id=buyer, amount_paise=paise)


# ----- Checkout session -------------------------------------------------------------------------------------
def test_create_topup_builds_an_inr_payment_session(env):
    from marketplace.payments.topup import create_topup
    db, fake = env
    url = create_topup('cus_1', 50000, client=fake, env={'SCOUT_PUBLIC_URL': PUBLIC_URL + '/'})
    assert url.startswith('https://checkout.stripe.test/')
    (_, _, params, _), = fake.calls_for('sessions')
    assert params['mode'] == 'payment' and params['customer'] == 'cus_1'
    assert params['allowed_payment_method_types'] == ['card'] and 'payment_method_types' not in params
    assert params['payment_intent_data']['description'] == 'Scout wallet top-up'  # no async methods (UPI, netbanking) that complete later
    (line,) = params['line_items']
    assert line['quantity'] == 1 and line['price_data']['currency'] == 'inr' and line['price_data']['unit_amount'] == 50000
    assert params['metadata'] == {'kind': 'wallet_topup', 'scout_env': SCOUT_ENV, 'customer_id': 'cus_1',
                                  'task_id': 'wallet-topup'}
    assert params['payment_intent_data']['metadata'] == params['metadata']
    assert params['success_url'] == f'{PUBLIC_URL}/#/wallet?topup=success&session_id={{CHECKOUT_SESSION_ID}}'
    assert params['cancel_url'] == f'{PUBLIC_URL}/#/wallet?topup=cancelled'
    assert params['billing_address_collection'] == 'required' and params['customer_update'] == {'name': 'auto', 'address': 'auto'}
    assert 'pack' not in params['metadata']


@pytest.mark.parametrize('bad', [0, -100, 9999, 1000001, 12345.5, '50000', True, None])
def test_create_topup_rejects_out_of_bounds_or_non_integer_paise(env, bad):
    from marketplace.payments.topup import create_topup
    db, fake = env
    with pytest.raises(ValueError):
        create_topup('cus_1', bad, client=fake, env={})
    assert fake.calls_for('sessions') == []


def test_create_topup_accepts_both_bounds(env):
    from marketplace.payments.topup import create_topup
    db, fake = env
    create_topup('cus_1', 10000, client=fake, env={})
    create_topup('cus_1', 1000000, client=fake, env={})
    assert [c[2]['line_items'][0]['price_data']['unit_amount'] for c in fake.calls_for('sessions')] == [10000, 1000000]


def test_urls_ignore_the_host_header_and_default_locally(env):
    from marketplace.payments.topup import create_topup
    db, fake = env
    create_topup('cus_1', 10000, client=fake, env={})
    assert fake.calls_for('sessions')[0][2]['success_url'] == 'http://localhost:5173/#/wallet?topup=success&session_id={CHECKOUT_SESSION_ID}'


# ----- Webhook credit ---------------------------------------------------------------------------------------
def test_topup_credited_only_by_webhook(env):
    from marketplace.payments.topup import create_topup
    db, fake = env
    create_topup('cus_1', 50000, client=fake, env={})  # creating the session (the redirect) credits nothing
    assert _balance(db) == 0
    assert _post(_client(db), _topup_event()).status_code == 200
    assert _balance(db) == 50000
    assert _balance(db, 'b2') == 0
    with db.tx() as conn:
        row = conn.one("SELECT payload FROM stripe_objects WHERE key='topup:cs_t1'")
    assert row is not None


def test_webhook_replay_credits_once(env):
    db, _ = env
    c = _client(db)
    assert _post(c, _topup_event(eid='evt_a')).json().get('duplicate') is None
    assert _post(c, _topup_event(eid='evt_a')).json()['duplicate'] is True  # the same event again
    _post(c, _topup_event(eid='evt_b'))  # a different event id for the same Checkout Session
    assert _balance(db) == 50000


@pytest.mark.parametrize('label,kw', [
    ('wrong env', dict(env_tag='someone-elses-env')),
    ('metadata customer mismatch', dict(meta_customer='cus_2')),
    ('unknown customer', dict(customer='cus_ghost')),
    ('not paid', dict(paid='unpaid')),
    ('subscription mode', dict(mode='subscription')),
    ('below minimum', dict(amount=9999)),
    ('above maximum', dict(amount=1000001)),
    ('not inr', dict(currency='usd')),
])
def test_refused_topup_sessions_credit_nothing(env, label, kw):
    db, _ = env
    assert _post(_client(db), _topup_event(**kw)).status_code == 200
    assert _balance(db) == 0 and _balance(db, 'b2') == 0, label


def test_credit_packs_and_topups_never_cross(env):
    from marketplace.payments.billing import CREDIT_PACKS, credit_balance
    db, _ = env
    c = _client(db)
    pack = {'id': 'evt_p', 'object': 'event', 'type': 'checkout.session.completed',
            'data': {'object': {'id': 'cs_pack', 'object': 'checkout.session', 'customer': 'cus_1', 'mode': 'payment',
                                'payment_status': 'paid', 'amount_total': CREDIT_PACKS['starter']['cents'],
                                'metadata': {'pack': 'starter', 'customer_id': 'cus_1', 'scout_env': SCOUT_ENV}}}}
    _post(c, pack)
    assert credit_balance('cus_1', db=db) == 500 and _balance(db) == 0  # a pack never credits the wallet
    _post(c, _topup_event())
    assert _balance(db) == 50000 and credit_balance('cus_1', db=db) == 500  # a top-up never grants credits
    # A top-up that also carries a pack tag is still only a top-up.
    mixed = _topup_event(eid='evt_m', session='cs_m')
    mixed['data']['object']['metadata']['pack'] = 'pro'
    _post(c, mixed)
    assert credit_balance('cus_1', db=db) == 500 and _balance(db) == 100000


# ----- Balance and pay --------------------------------------------------------------------------------------
def test_pay_refused_above_wallet_balance(env):
    from marketplace.payments.wallet import InsufficientWalletBalance
    db, fake = env
    w = _wallet(db, fake)
    with pytest.raises(InsufficientWalletBalance) as exc:
        _pay(w)
    assert exc.value.code == 'insufficient_wallet_balance' and str(exc.value) == 'insufficient_wallet_balance'
    assert fake.calls_for('payment_intents') == [] and fake.calls_for('customers', 'retrieve') == []  # before Stripe
    _fund(db, 10000)
    p = _pay(w)  # exactly the balance is fine
    assert p.status == 'succeeded' and _balance(db) == 0
    with pytest.raises(InsufficientWalletBalance):
        _pay(w, approval='ap2', paise=100)
    assert len(fake.calls_for('payment_intents')) == 1


def test_declined_purchase_returns_balance(env):
    db, fake = env
    w = _wallet(db, fake)
    _fund(db, 20000)
    fake.payment_methods['cus_1'] = 'pm_card_chargeDeclined'
    p = _pay(w, paise=15000)
    assert p.status == 'declined' and _balance(db) == 20000  # a decline debits nothing
    fake.payment_methods['cus_1'] = 'pm_card_visa'
    ok = _pay(w, approval='ap2', paise=15000)
    assert ok.status == 'succeeded' and _balance(db) == 5000
    w.refund(ok)
    assert _balance(db) == 20000  # a refund credits the amount back


def test_replayed_pay_is_not_a_second_debit(env):
    db, fake = env
    w = _wallet(db, fake)
    _fund(db, 20000)
    a, b = _pay(w, paise=15000), _pay(w, paise=15000)  # same approval: replay returns the stored payment
    assert a == b and _balance(db) == 5000 and len(fake.calls_for('payment_intents')) == 1


def test_balance_is_per_buyer(env):
    from marketplace.payments.wallet import InsufficientWalletBalance
    db, fake = env
    _fund(db, 50000, buyer='b2', session='cs_b2')
    w = _wallet(db, fake)
    with pytest.raises(InsufficientWalletBalance):
        _pay(w)  # b1 cannot spend b2's money
    assert _balance(db, 'b2') == 50000 and _balance(db, 'b1') == 0


def test_check_runs_on_the_callers_connection(env):
    """The balance is read inside the pay transaction: a top-up and a debit written earlier on that same
    (uncommitted) connection both count, which is what keeps two concurrent payments from both passing."""
    from marketplace.payments.settlement_stripe import _BoundDb
    from marketplace.payments.topup import credit_topup
    from marketplace.payments.wallet import InsufficientWalletBalance
    db, fake = env
    seen = []
    with pytest.raises(InsufficientWalletBalance):
        with db.tx() as conn:
            bound = _wallet(db, fake)
            bound.db = _BoundDb(conn, db)
            credit_topup(conn, session_id='cs_in_tx', buyer_id='b1', amount_paise=10000)
            seen.append(_pay(bound).status)  # sees the same-transaction credit
            _pay(bound, approval='ap2', paise=100)  # and the first debit: the balance is now 0
    # The refused payment rolled the transaction back (top-up and payment row gone), but the durable PI record of the
    # first charge survives and is held as pending until a payment row exists: the hold is never lost.
    assert seen == ['succeeded'] and _balance(db) == -10000


def test_enforcement_defaults_on_and_can_be_switched_off_explicitly(env):
    db, fake = env
    assert _wallet(db, fake).enforce_balance is True
    legacy = _wallet(db, fake, enforce_balance=False)
    assert _pay(legacy).status == 'succeeded'  # no top-up needed for legacy fixtures only


def test_settlement_wallet_copy_keeps_enforcement(env):
    from marketplace.payments.settlement_stripe import StripeSettlement
    db, fake = env
    with db.tx() as conn:
        assert StripeSettlement(db, _wallet(db, fake))._wallet(conn).enforce_balance is True
        assert StripeSettlement(db, _wallet(db, fake, enforce_balance=False))._wallet(conn).enforce_balance is False


def test_processing_payment_holds_balance(env):
    from marketplace.payments.wallet import InsufficientWalletBalance
    db, fake = env
    w = _wallet(db, fake)
    _fund(db, 20000)
    fake.intent_status = 'processing'
    with pytest.raises(ValueError, match='processing'):
        _pay(w, paise=15000)  # no payment row yet, but the money may be moving
    assert _balance(db) == 5000
    with pytest.raises(InsufficientWalletBalance):
        _pay(w, approval='ap2', paise=10000)  # a second payment cannot spend the held amount
    # The re-check of the same approval does not count against itself, and settles to one debit.
    fake.retrieve_status['pi_fake1'] = 'succeeded'
    assert _pay(w, paise=15000).status == 'succeeded' and _balance(db) == 5000
    assert len(fake.calls_for('payment_intents')) == 1


def test_processing_payment_that_fails_releases_the_hold(env):
    db, fake = env
    w = _wallet(db, fake)
    _fund(db, 20000)
    fake.intent_status = 'processing'
    with pytest.raises(ValueError):
        _pay(w, paise=15000)
    assert _balance(db) == 5000
    fake.retrieve_status['pi_fake1'] = 'canceled'
    assert _pay(w, paise=15000).status == 'declined' and _balance(db) == 20000


def test_async_payment_succeeded_credits_once(env):
    db, _ = env
    c = _client(db)
    _post(c, _topup_event(eid='evt_c', paid='unpaid'))  # completed, not yet paid: nothing
    assert _balance(db) == 0
    late = _topup_event(eid='evt_s1')
    late['type'] = 'checkout.session.async_payment_succeeded'
    _post(c, late)
    assert _balance(db) == 50000
    again = _topup_event(eid='evt_s2')
    again['type'] = 'checkout.session.async_payment_succeeded'
    _post(c, again)
    _post(c, _topup_event(eid='evt_c2'))  # a later completed event for the same session
    assert _balance(db) == 50000
    bad = _topup_event(eid='evt_s3', session='cs_other', env_tag='elsewhere')
    bad['type'] = 'checkout.session.async_payment_succeeded'
    _post(c, bad)
    assert _balance(db) == 50000  # the same ownership checks apply


def test_async_payment_failed_credits_nothing(env):
    db, _ = env
    failed = _topup_event(eid='evt_f', paid='unpaid')
    failed['type'] = 'checkout.session.async_payment_failed'
    assert _post(_client(db), failed).status_code == 200
    assert _balance(db) == 0


# ----- Routes -----------------------------------------------------------------------------------------------
def _api(db, fake):
    from marketplace.billing_api import billing_router
    app = FastAPI()
    app.include_router(billing_router(db, fake))
    return TestClient(app)


def _demo_id():
    from marketplace.auth import DEMO_USER
    return DEMO_USER.id


def test_wallet_route_shows_only_the_signed_in_users_balance(env):
    from marketplace.onboarding import OnboardingService, seed_demo_user
    db, fake = env
    seed_demo_user(OnboardingService(db))
    client = _api(db, fake)
    r = client.get('/api/billing/wallet')
    assert r.status_code == 200
    assert r.json() == {'balance_paise': 0, 'currency': 'INR', 'min_topup_paise': 10000, 'max_topup_paise': 1000000}
    _fund(db, 12300, buyer=_demo_id(), session='cs_demo')
    _fund(db, 99900, buyer='b2', session='cs_other')
    assert client.get('/api/billing/wallet').json()['balance_paise'] == 12300
    assert client.get('/api/billing/wallet?buyer_id=b2').json()['balance_paise'] == 12300  # a query param is ignored


def test_topup_route_derives_the_customer_and_validates_amount(env):
    from marketplace.onboarding import OnboardingService, seed_demo_user
    db, fake = env
    seed_demo_user(OnboardingService(db))
    client = _api(db, fake)
    r = client.post('/api/billing/wallet/topup', json={'amount_paise': 50000})
    assert r.status_code == 200 and r.json()['url'].startswith('https://checkout.stripe.test/')
    (_, _, params, _), = fake.calls_for('sessions')
    with db.tx() as c:
        cid = c.one('SELECT stripe_customer_id FROM buyer_agents WHERE buyer_id=?', (_demo_id(),))['stripe_customer_id']
    assert params['customer'] == cid and params['metadata']['customer_id'] == cid
    assert params['metadata']['kind'] == 'wallet_topup'
    for bad in ({'amount_paise': 9999}, {'amount_paise': 1000001}, {'amount_paise': 500.5}, {'amount_paise': '500'},
                {'amount_paise': True}, {}, {'amount_paise': 50000, 'buyer_id': 'b2'}, {'amount_paise': 50000, 'customer': 'x'}):
        r = client.post('/api/billing/wallet/topup', json=bad)
        assert r.status_code == 422 and r.json()['detail']['code'] == 'invalid_request', bad
        assert '1000001' not in r.text and 'b2' not in r.text  # nothing submitted is reflected
    assert len(fake.calls_for('sessions')) == 1

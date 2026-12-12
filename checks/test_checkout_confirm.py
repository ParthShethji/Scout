"""Back from Stripe Checkout, the app confirms the session server-side (Stripe is asked directly) and credits through the
same webhook path, so a server Stripe cannot reach (local dev) still credits, and webhook + confirm never double-credit."""
import os

import pytest

from marketplace.payments.billing import CREDIT_PACKS, credit_balance
from marketplace.payments.stripe_client import SCOUT_ENV
from marketplace.payments.topup import TOPUP_KIND, TOPUP_TASK_ID, wallet_balance
from marketplace.payments.webhooks import _process, confirm_checkout


class _Sessions:
    def __init__(self, sessions): self.sessions, self.calls = sessions, []
    def retrieve(self, session_id, params=None, options=None):
        self.calls.append(session_id)
        if session_id not in self.sessions:
            raise LookupError(session_id)
        return dict(self.sessions[session_id])


class _Client:
    def __init__(self, sessions):
        class V1: pass
        class Checkout: pass
        self.v1, self.v1.checkout = V1(), Checkout()
        self.v1.checkout.sessions = _Sessions(sessions)


def topup_session(sid='cs_test_top', customer='cus_1', paid='paid', amount=50000):
    return {'id': sid, 'object': 'checkout.session', 'mode': 'payment', 'customer': customer, 'currency': 'inr',
            'payment_status': paid, 'amount_total': amount,
            'metadata': {'kind': TOPUP_KIND, 'scout_env': SCOUT_ENV, 'customer_id': customer, 'task_id': TOPUP_TASK_ID}}


def pack_session(sid='cs_test_pack', customer='cus_1'):
    return {'id': sid, 'object': 'checkout.session', 'mode': 'payment', 'customer': customer, 'currency': 'usd',
            'payment_status': 'paid', 'amount_total': CREDIT_PACKS['starter']['cents'],
            'metadata': {'pack': 'starter', 'scout_env': SCOUT_ENV, 'customer_id': customer}}


@pytest.fixture
def db():
    from marketplace.db import isolated_database
    if not os.environ.get('DATABASE_URL'):
        pytest.skip('needs DATABASE_URL')
    with isolated_database() as db:
        with db.tx() as c:
            for buyer, cus in (('b1', 'cus_1'), ('b2', 'cus_2')):
                c.execute('INSERT INTO buyer_agents(buyer_id,name,taste_profile,stripe_customer_id) VALUES(?,?,?::jsonb,?)',
                          (buyer, buyer, '{}', cus))
        yield db


def _wallet(db, buyer='b1'):
    with db.tx() as c:
        return wallet_balance(c, buyer)


def test_confirm_credits_a_paid_topup_once_even_with_the_webhook(db):
    client = _Client({'cs_test_top': topup_session()})
    assert confirm_checkout(db, client, 'cs_test_top', 'cus_1')['confirmed'] is True
    assert confirm_checkout(db, client, 'cs_test_top', 'cus_1')['confirmed'] is True  # repeat: no second credit
    _process(db, {'id': 'evt_1', 'type': 'checkout.session.completed', 'data': {'object': topup_session()}})
    assert _wallet(db) == 50000


def test_confirm_grants_a_paid_credit_pack(db):
    client = _Client({'cs_test_pack': pack_session()})
    before = credit_balance('b1', db=db)
    confirm_checkout(db, client, 'cs_test_pack', 'cus_1')
    assert credit_balance('b1', db=db) == before + CREDIT_PACKS['starter']['credits']


def test_confirm_refuses_another_buyers_session(db):
    client = _Client({'cs_test_top': topup_session(customer='cus_2')})
    with pytest.raises(LookupError):
        confirm_checkout(db, client, 'cs_test_top', 'cus_1')
    assert _wallet(db, 'b1') == 0 and _wallet(db, 'b2') == 0


def test_unpaid_session_credits_nothing_and_can_confirm_later(db):
    sessions = {'cs_test_top': topup_session(paid='unpaid')}
    client = _Client(sessions)
    assert confirm_checkout(db, client, 'cs_test_top', 'cus_1') == {'confirmed': False, 'pending': True}
    sessions['cs_test_top'] = topup_session()  # Stripe settles it afterwards
    assert confirm_checkout(db, client, 'cs_test_top', 'cus_1')['confirmed'] is True
    assert _wallet(db) == 50000


def test_success_urls_carry_the_checkout_session_placeholder():
    from marketplace.payments import billing, topup
    assert '{CHECKOUT_SESSION_ID}' in topup._urls({})[0]
    assert '{CHECKOUT_SESSION_ID}' in billing._urls({})[0]


def test_confirm_route_only_for_the_signed_in_buyer(db):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from marketplace.auth import DEMO_USER
    from marketplace.billing_api import billing_router
    with db.tx() as c:
        c.execute('INSERT INTO buyer_agents(buyer_id,name,taste_profile,stripe_customer_id) VALUES(?,?,?::jsonb,?)',
                  (DEMO_USER.id, 'Demo', '{}', 'cus_demo'))
    client = _Client({'cs_test_mine123456': topup_session('cs_test_mine123456', 'cus_demo'),
                      'cs_test_other12345': topup_session('cs_test_other12345', 'cus_1')})
    app = FastAPI(); app.include_router(billing_router(db, client))
    http = TestClient(app)
    assert http.post('/api/billing/checkout/confirm', json={'session_id': 'cs_test_mine123456'}).json() == {'confirmed': True}
    assert http.post('/api/billing/checkout/confirm', json={'session_id': 'cs_test_other12345'}).status_code == 404
    assert http.post('/api/billing/checkout/confirm', json={'session_id': 'not-a-session'}).status_code == 422
    assert http.get('/api/billing/wallet').json()['balance_paise'] == 50000
    assert _wallet(db, 'b1') == 0

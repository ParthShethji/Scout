"""P1: ledger payouts. Scout charges the buyer on its own platform account (INR, with a description) and records
each payee's share and Scout's fee in stripe_objects (kind ``payout``); no Connect account, transfer or
application fee is ever used in ``ledger`` mode. The Connect path stays behind SCOUT_PAYOUT_MODE=connect.

Offline: FakeStripe only, isolated database schemas, no live Stripe or model calls.
"""
import json
import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from checks._fake_stripe import FakeStripe
import marketplace.db  # noqa: F401,E402  (loads .env before the skip check below)

RATE = Decimal('85')
NOW = datetime(2026, 12, 12, tzinfo=timezone.utc)
CONNECT_KEYS = ('transfer_data', 'application_fee_amount', 'on_behalf_of', 'reverse_transfer', 'refund_application_fee')

pytestmark = pytest.mark.skipif(not os.environ.get('DATABASE_URL'), reason='needs DATABASE_URL')


def _buyer(db, bid='b1', cus='cus_1'):
    with db.tx() as conn:
        conn.execute('INSERT INTO buyer_agents(buyer_id,name,taste_profile,stripe_customer_id) VALUES(?,?,?::jsonb,?)',
                     (bid, 'Buyer', '{}', cus))


def _wallet(db, fake, mode='ledger'):
    from marketplace.payments.wallet import StripeAgentWallet
    return StripeAgentWallet(db, fake, inr_per_usd=RATE, enforce_balance=False, payout_mode=mode)


def _pay(w, approval='ap1', paise=184001, merchant='Cake Co', **kw):
    kw.setdefault('payee', 'cake-co')
    kw.setdefault('payee_kind', 'seller')
    kw.setdefault('payee_name', 'Cake Co')
    return w.pay(buyer_id='b1', approval_id=approval, amount_paise=paise, merchant=merchant,
                 merchant_account_id=None, fee_bps=500, task_id='t1', **kw)


def _payouts(db):
    with db.tx() as c:
        return [{'key': r['key'], 'object_id': r['object_id'], **(r['payload'] if isinstance(r['payload'], dict)
                                                                  else json.loads(r['payload']))}
                for r in c.all("SELECT key, object_id, payload FROM stripe_objects WHERE kind='payout' ORDER BY key")]


def _no_connect(fake):
    assert fake.calls_for('accounts') == [] and fake.calls_for('account_links') == []
    for name in ('payment_intents', 'refunds'):
        for _, _, params, _ in fake.calls_for(name):
            assert not set(CONNECT_KEYS) & set(params), params


@pytest.fixture
def env():
    from marketplace.db import isolated_database
    with isolated_database() as db:
        _buyer(db)
        fake = FakeStripe()
        yield db, fake


def test_payout_mode_defaults_to_ledger():
    from marketplace.payments.payouts import payout_mode
    assert payout_mode({}) == 'ledger' and payout_mode({'SCOUT_PAYOUT_MODE': ' Connect '}) == 'connect'
    with pytest.raises(ValueError):
        payout_mode({'SCOUT_PAYOUT_MODE': 'transfers'})


def test_ledger_charge_is_inr_with_description_and_no_connect(env):
    db, fake = env
    p = _pay(_wallet(db, fake))
    assert p.status == 'succeeded' and p.currency == 'inr'
    assert p.amount_paise == 184001 and p.amount_cents == 184001 and p.fee_cents == 0 and p.merchant_account_id is None
    (_, _, params, options), = fake.calls_for('payment_intents')
    assert params['currency'] == 'inr' and params['amount'] == 184001
    assert params['description'] == 'Scout purchase from Cake Co' and len(params['description']) <= 200
    assert params['customer'] == 'cus_1' and params['payment_method'] == 'pm_card_visa'
    assert params['confirm'] is True and params['off_session'] is True and params['capture_method'] == 'automatic'
    meta = params['metadata']
    assert meta['payee'] == 'cake-co' and meta['payee_kind'] == 'seller' and meta['fee_bps'] == '500'
    assert meta['approval_id'] == 'ap1' and meta['task_id'] == 't1' and meta['scout_env'] and meta['merchant'] == 'Cake Co'
    assert options['idempotency_key'] == 'pay:ap1'
    _no_connect(fake)
    with db.tx() as c:
        row = c.one('SELECT * FROM agent_payments WHERE approval_id=?', ('ap1',))
    assert row['currency'] == 'inr' and row['merchant_account_id'] is None
    assert row['amount_cents'] == 184001 and row['amount_paise'] == 184001 and row['fee_cents'] == 0
    # A long merchant name is cut to Stripe's limit; the description never carries buyer data.
    _pay(_wallet(db, fake), approval='ap2', paise=100, merchant='M' * 400)
    desc = fake.calls_for('payment_intents')[-1][2]['description']
    assert len(desc) <= 200 and desc.startswith('Scout purchase from M') and 'b1' not in desc and 'cus_1' not in desc
    # Ledger mode refuses a Connect destination outright and never calls Stripe for it.
    n = len(fake.calls)
    with pytest.raises(ValueError):
        _wallet(db, fake).pay(buyer_id='b1', approval_id='ap3', amount_paise=100, merchant='X',
                              merchant_account_id='acct_x', fee_bps=500, payee='x', payee_kind='seller')
    with pytest.raises(ValueError):
        _pay(_wallet(db, fake), approval='ap4', payee_kind='bank')
    assert len(fake.calls) == n


def test_payout_row_split_and_idempotent(env):
    db, fake = env
    w = _wallet(db, fake)
    a = _pay(w)
    b = _pay(w)
    assert a == b and len(fake.calls_for('payment_intents')) == 1
    (row,) = _payouts(db)
    fee = -(-184001 * 500 // 10000)  # ceil: 9200.05 -> 9201
    assert fee == 9201
    assert row['key'] == 'payout:ap1' and row['object_id'] == a.payment_intent_id
    assert {k: row[k] for k in ('payee', 'payee_kind', 'payee_name', 'gross_paise', 'fee_paise', 'net_paise', 'status',
                                'approval_id', 'task_id')} == {
        'payee': 'cake-co', 'payee_kind': 'seller', 'payee_name': 'Cake Co', 'gross_paise': 184001,
        'fee_paise': 9201, 'net_paise': 184001 - 9201, 'status': 'pending', 'approval_id': 'ap1', 'task_id': 't1'}
    from marketplace.payments.payouts import split
    assert split(184001, 500) == (9201, 174800) and split(100, 0) == (0, 100) and split(1, 1) == (1, 0)
    # A decline writes no payout row.
    fake.payment_methods['cus_1'] = 'pm_card_chargeDeclined'
    assert _pay(w, approval='ap2').status == 'declined'
    assert [r['key'] for r in _payouts(db)] == ['payout:ap1']
    # A processing PI writes no payout row until a later pay() sees it succeed.
    fake.payment_methods['cus_1'] = 'pm_card_visa'
    fake.intent_status = 'processing'
    with pytest.raises(ValueError, match='processing'):
        _pay(w, approval='ap3', paise=5000)
    assert [r['key'] for r in _payouts(db)] == ['payout:ap1']
    pi = fake.calls_for('payment_intents')[-1]
    fake.retrieve_status[next(reversed(fake.v1.payment_intents.objs))] = 'succeeded'
    assert _pay(w, approval='ap3', paise=5000).status == 'succeeded'
    assert [r['key'] for r in _payouts(db)] == ['payout:ap1', 'payout:ap3'] and pi


def test_refund_reverses_payout_once(env):
    db, fake = env
    w = _wallet(db, fake)
    p = _pay(w)
    r1 = w.refund(p)
    r2 = w.refund(p)
    assert r1.status == r2.status == 'refunded'
    (_, _, params, options), = fake.calls_for('refunds')
    assert params['payment_intent'] == p.payment_intent_id and options['idempotency_key'] == 'refund:ap1'
    _no_connect(fake)
    rows = _payouts(db)
    assert len(rows) == 1 and rows[0]['status'] == 'reversed' and rows[0]['gross_paise'] == 184001


def _seed_deal(db, seller='s1', name='Cake Co', amount=205000):
    from checks.test_s_settlement import _seed_deal as seed
    deal = seed(db, amount=amount, seller=seller, buyer='b2')
    with db.tx() as c:
        c.execute('UPDATE agents SET name=? WHERE agent_id=?', (name, seller))
    return deal


def test_store_and_seller_payees():
    """Both callers name the payee without any Connect call: the store provider and the seller's agent_id."""
    from checks.test_i_task_flow import REQUEST, give_credits, make_world, ok
    with make_world('ledger') as w:
        give_credits(w.db)
        client = w.client
        tid = ok(client.post('/api/tasks', json={'text': REQUEST}), 201)['task_id']
        view = ok(client.get(f'/api/tasks/{tid}'))
        cake = next(l['line_id'] for l in view['lines'] if l['tier'] == 'local')
        ok(client.post(f'/api/tasks/{tid}/cart/fill', json={}))
        ok(client.post(f'/api/tasks/{tid}/lines/{cake}/source'))
        w.now[0] += timedelta(seconds=1)
        ok(client.post(f'/api/tasks/{tid}/lines/{cake}/negotiate'))
        deal = ok(client.post(f'/api/tasks/{tid}/lines/{cake}/accept'))
        view = ok(client.post(f'/api/tasks/{tid}/approval'))
        pay = {c['scope']: c['payment'] for c in view['approval']['components']}
        assert pay['store:zepto']['currency'] == 'inr' and pay['store:zepto']['fee_inr_paise'] == 375  # ceil(7500*5%)
        ok(client.post(f'/api/tasks/{tid}/approval/approve'))
        view = ok(client.post(f'/api/tasks/{tid}/execute'))
        _no_connect(w.fake)
        intents = [p for _, _, p, _ in w.fake.calls_for('payment_intents')]
        assert len(intents) == 3 and all(p['currency'] == 'inr' and p['description'] for p in intents)
        assert sorted(p['amount'] for p in intents) == sorted([7500, 89900, deal['agreed_paise']])
        rows = {r['payee']: r for r in _payouts(w.db)}
        assert set(rows) == {'zepto', 'shopify', 'crumbs'}
        assert rows['zepto']['payee_kind'] == rows['shopify']['payee_kind'] == 'store'
        assert rows['crumbs']['payee_kind'] == 'seller' and rows['crumbs']['payee_name'] == 'Crumbs & Co.'
        assert rows['crumbs']['approval_id'] == f"deal:{deal['deal_id']}"
        assert all(r['fee_paise'] + r['net_paise'] == r['gross_paise'] and r['status'] == 'pending'
                   for r in rows.values())
        with w.db.tx() as c:
            assert c.one("SELECT count(*) n FROM agent_payments WHERE currency='inr' AND merchant_account_id IS NULL "
                         "AND fee_cents=0 AND amount_cents=amount_paise")['n'] == 3
        # Receipts and the timeline say what happened: paid to Scout, payout pending, Scout's fee.
        zepto = rows['zepto']
        summary = f"Paid ₹75 to Scout · ₹71.25 to Zepto (payout pending) · Scout fee ₹3.75"
        assert zepto['gross_paise'] == 7500 and zepto['fee_paise'] == 375
        receipts = view['receipts']
        assert summary in [r.get('summary') for r in receipts]
        assert all(r['payout_status'] == 'pending' and 'reached' not in r['summary'] for r in receipts)
        assert all(r['dashboard_url'].startswith('https://dashboard.stripe.com/test/payments/pi_') for r in receipts)
        timeline = ok(client.get(f'/api/tasks/{tid}/timeline'))
        details = [ev for ev in timeline['events'] if ev.get('detail') == summary or ev.get('title') == summary]
        assert details and details[0]['links'][0]['url'].startswith('https://dashboard.stripe.com/test/payments/pi_')
        text = json.dumps(timeline)
        assert 'paid to Zepto' not in text and 'paid to Crumbs' not in text  # never claims money reached a payee
        # A dispute refunds the seller charge and reverses its payout row (never a second row).
        ok(client.post(f'/api/tasks/{tid}/lines/{cake}/dispute'))
        rows = {r['payee']: r for r in _payouts(w.db)}
        assert len(rows) == 3 and rows['crumbs']['status'] == 'reversed'
        _no_connect(w.fake)


def test_seed_scripts_create_no_accounts_in_ledger_mode(capsys):
    from marketplace.db import isolated_database
    from marketplace.payments.settlement_stripe import seed_payees
    from marketplace.seed import seed
    from scripts.stripe.seed_sellers import seed_sellers
    with isolated_database() as db:
        seed(db)
        fake = FakeStripe()
        assert seed_payees(db, fake, payout_mode='ledger') == {}
        sellers = seed_sellers(db, fake, payout_mode='ledger')
        assert set(sellers) >= {'crumbs'} and all(v is None for v in sellers.values())
        assert fake.calls == []
        with db.tx() as c:
            assert c.one("SELECT count(*) n FROM listings WHERE agent_id='crumbs'")['n'] >= 1


def test_seed_scripts_say_so_in_ledger_mode(monkeypatch, capsys):
    from scripts.stripe import seed_payees as payees_mod
    monkeypatch.setenv('SCOUT_PAYOUT_MODE', 'ledger')
    monkeypatch.setenv('STRIPE_SECRET_KEY', 'sk_test_unused')
    assert payees_mod.main([]) == 0
    out = capsys.readouterr().out
    assert 'ledger' in out and 'no Stripe accounts' in out


def _biz(db, mode='ledger'):
    from checks.test_i_business import Harness
    return Harness(db, payout_mode=mode)


def test_business_payout_step_promotes_without_stripe_onboarding():
    from checks.test_i_business import OWNER, OTHER, signup
    from marketplace.db import isolated_database
    from marketplace.payments.payouts import LEDGER_MESSAGE
    from marketplace.seed import seed
    assert LEDGER_MESSAGE == 'Scout collects payment and records your earnings. Bank payouts are coming soon.'
    with isolated_database() as db:
        seed(db)
        h = _biz(db)
        view = signup(h)
        assert view['status'] == 'probation' and view['steps']['payout'] is False
        r = h.http.post('/api/business/me/payout')
        assert r.status_code == 200, r.text
        body = r.json()
        assert body['payout_setup'] == 'ledger' and body['message'] == LEDGER_MESSAGE and 'url' not in body
        assert h.fake.calls == []  # no account, no account link, no Stripe call at all
        me = h.http.get('/api/business/me').json()
        assert me['status'] == 'active' and me['steps']['payout'] is True
        assert me['payout'] == {'connected': False, 'setup': 'ledger', 'message': LEDGER_MESSAGE}
        assert h.http.post('/api/business/me/payout').status_code == 200  # re-entrant
        # Suspended businesses are never reactivated and seeded sellers are never touched.
        h.user = OTHER
        other = signup(h, 'Other Bakery')
        with db.tx() as c:
            c.execute("UPDATE agents SET status='suspended' WHERE agent_id=?", (other['business_id'],))
        assert h.http.post('/api/business/me/payout').status_code == 200
        with db.tx() as c:
            assert c.one('SELECT status FROM agents WHERE agent_id=?', (other['business_id'],))['status'] == 'suspended'
        h.user = OWNER
        assert h.fake.calls == []


def test_payouts_route_owner_only_and_no_buyer_identity():
    from checks.test_i_business import OWNER, OTHER, signup
    from marketplace.db import isolated_database
    from marketplace.payments.payouts import record_payout, reverse_payout
    from marketplace.seed import seed
    with isolated_database() as db:
        seed(db)
        h = _biz(db)
        mine = signup(h)['business_id']
        h.user = OTHER
        theirs = signup(h, 'Other Bakery')['business_id']
        h.user = OWNER
        with db.tx() as c:
            assert record_payout(c, approval_id='deal:d1', task_id='d1', payment_intent_id='pi_1', payee=mine,
                                 payee_kind='seller', payee_name='Test Bakery', gross_paise=100001, fee_bps=500)
            assert not record_payout(c, approval_id='deal:d1', task_id='d1', payment_intent_id='pi_1', payee=mine,
                                     payee_kind='seller', payee_name='Test Bakery', gross_paise=100001, fee_bps=500)
            record_payout(c, approval_id='deal:d2', task_id='d2', payment_intent_id='pi_2', payee=mine,
                          payee_kind='seller', payee_name='Test Bakery', gross_paise=5000, fee_bps=500)
            record_payout(c, approval_id='deal:d3', task_id='d3', payment_intent_id='pi_3', payee=theirs,
                          payee_kind='seller', payee_name='Other Bakery', gross_paise=7000, fee_bps=500)
            record_payout(c, approval_id='store:x', task_id='t', payment_intent_id='pi_4', payee=mine,
                          payee_kind='store', payee_name='Spoof', gross_paise=9000, fee_bps=500)
            assert reverse_payout(c, 'deal:d2') and not reverse_payout(c, 'deal:d2')
        r = h.http.get('/api/business/me/payouts')
        assert r.status_code == 200, r.text
        items = r.json()['items']
        assert sorted((i['gross_paise'], i['fee_paise'], i['net_paise'], i['status']) for i in items) == [
            (5000, 250, 4750, 'reversed'), (100001, 5001, 95000, 'pending')]
        assert all(set(i) == {'gross_paise', 'fee_paise', 'net_paise', 'status', 'date'} and i['date'] for i in items)
        text = json.dumps(r.json())
        for leak in ('b1', 'buyer', 'cus_', 'pi_', 'deal:', 'approval', 'task'):
            assert leak not in text, leak
        h.user = OTHER
        assert [i['gross_paise'] for i in h.http.get('/api/business/me/payouts').json()['items']] == [7000]
        h.user = type(OWNER)(id='owner-nobody', email='n@scout.test')
        assert h.http.get('/api/business/me/payouts').status_code == 404


def test_connect_mode_still_uses_destination(env):
    db, fake = env
    w = _wallet(db, fake, mode='connect')
    p = w.pay(buyer_id='b1', approval_id='ap1', amount_paise=184000, merchant='Cake Co',
              merchant_account_id='acct_s1', fee_bps=500)
    assert p.currency == 'usd' and p.amount_cents == 2165 and p.fee_cents == 109
    params = fake.calls_for('payment_intents')[0][2]
    assert params['currency'] == 'usd' and params['transfer_data'] == {'destination': 'acct_s1'}
    assert params['application_fee_amount'] == 109
    w.refund(p)
    refund = fake.calls_for('refunds')[0][2]
    assert refund['reverse_transfer'] is True and refund['refund_application_fee'] is True
    assert _payouts(db) == []
    with db.tx() as c:
        assert c.one("SELECT currency FROM agent_payments WHERE approval_id='ap1'")['currency'] == 'usd'
    # The settlement hold still creates the seller's Connect account in connect mode.
    from marketplace.payments.settlement_stripe import StripeSettlement
    deal = _seed_deal(db, amount=205000)
    s = StripeSettlement(db, w)
    with db.tx() as c:
        s.hold(c, deal, NOW)
    assert len(fake.calls_for('accounts')) == 1
    assert fake.calls_for('payment_intents')[-1][2]['transfer_data']['destination'].startswith('acct_')

import os
import uuid
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from checks._fake_stripe import FakeStripe
from marketplace.payments.stripe_client import stripe_client

RATE = Decimal('85')
NOW = datetime(2026, 12, 12, tzinfo=timezone.utc)


def _seed_deal(db, deal_id='d1', amount=205000, buyer='b1', seller='s1'):
    """Minimal FK chain: seller -> listing -> buyer -> need -> rfq -> thread -> deal."""
    with db.tx() as c:
        c.execute("INSERT INTO buyer_agents(buyer_id,name,taste_profile,stripe_customer_id) VALUES(?,?,?::jsonb,?)",
                  (buyer, 'Buyer', '{}', 'cus_1'))
        c.execute("INSERT INTO agents(agent_id,owner_id,name,status,completed_deals,disputed_deals,avg_rating,avg_response_secs)"
                  " VALUES(?,?,?,?,?,?,?,?)", (seller, 'o', 'Cake Co', 'active', 0, 0, 4.5, 1.0))
        c.execute("INSERT INTO categories(path) VALUES ('a.b.c')")
        c.execute("INSERT INTO listings(listing_id,agent_id,title,description,category,attributes,price,min_acceptable_price,"
                  "stock,city,ships_to,accepted_rails,embedding) VALUES(?,?,?,?,'a.b.c','{}'::jsonb,?,?,1,'Bengaluru','[]'::jsonb,"
                  "'[]'::jsonb,array_fill(0::real, ARRAY[64])::vector)", ('l1', seller, 'Cake', 'Cake', amount, amount))
        c.execute("INSERT INTO needs VALUES (?,?,?::jsonb,?::jsonb,?)", ('n1', buyer, '{}', '{}', NOW.isoformat()))
        c.execute("INSERT INTO rfqs VALUES (?,?,?,?,?,?)", ('r1', 'n1', NOW.isoformat(), 'CLOSED', 1, 1))
        c.execute("INSERT INTO rfq_candidates VALUES (?,?)", ('r1', 'l1'))
        c.execute("INSERT INTO threads VALUES (?,?,?,?,?,?::jsonb)", ('t1', 'r1', 'l1', 'AGREED', 1, '{}'))
        c.execute("INSERT INTO deals VALUES (?,?,?,?,?,?,?,?,?,?)",
                  (deal_id, 'n1', 't1', 'l1', 'AGREED', amount, 'razorpay', 'INR', NOW.isoformat(), 0))
        return c.one('SELECT * FROM deals WHERE deal_id=?', (deal_id,))


@pytest.fixture
def env():
    from marketplace.db import isolated_database
    from marketplace.payments.settlement_stripe import StripeSettlement
    from marketplace.payments.wallet import StripeAgentWallet
    if not os.environ.get('DATABASE_URL'):
        pytest.skip('needs DATABASE_URL')
    with isolated_database() as db:
        fake = FakeStripe()
        deal = _seed_deal(db)
        # Connect payout path, selected explicitly (ledger mode is covered by checks/test_p_ledger_payouts.py).
        wallet = StripeAgentWallet(db, fake, inr_per_usd=RATE, enforce_balance=False, payout_mode='connect')
        yield db, fake, deal, StripeSettlement(db, wallet)


def _hold(db, s, deal):
    with db.tx() as c:
        return s.hold(c, deal, NOW)


def test_hold_charges_seller_with_fee(env):
    db, fake, deal, s = env
    r = _hold(db, s, deal)
    (_, _, params, options), = fake.calls_for('payment_intents')
    assert params['amount'] == 2412 and params['application_fee_amount'] == 121
    assert params['transfer_data']['destination'].startswith('acct_')
    assert options['idempotency_key'] == 'pay:deal:d1'
    assert r['status'] == 'HELD' and r['amount'] == 205000 and r['test_mode'] is True
    with db.tx() as c:
        assert s.status(c, 'd1') == 'HELD'
        assert c.one("SELECT stripe_account_id FROM agents WHERE agent_id='s1'")['stripe_account_id'] == \
            params['transfer_data']['destination']
        assert c.one('SELECT status FROM agent_payments WHERE approval_id=?', ('deal:d1',))['status'] == 'succeeded'
    assert _hold(db, s, deal) == r and len(fake.calls_for('payment_intents')) == 1


def test_decline_raises_and_records_nothing(env):
    db, fake, deal, s = env
    fake.payment_methods['cus_1'] = 'pm_card_chargeDeclined'
    with pytest.raises(ValueError, match='declined'):
        _hold(db, s, deal)
    with db.tx() as c:
        assert s.status(c, 'd1') == 'NONE'
        assert c.one('SELECT 1 AS x FROM settlement_operations WHERE deal_id=?', ('d1',)) is None


def test_release_moves_no_money(env):
    db, fake, deal, s = env
    _hold(db, s, deal)
    n = len(fake.calls)
    with db.tx() as c:
        r = s.release(c, deal, NOW)
        assert r['status'] == 'RELEASED' and s.release(c, deal, NOW) == r
        assert s.status(c, 'd1') == 'RELEASED'
    assert len(fake.calls) == n
    with db.tx() as c:
        with pytest.raises(ValueError):
            s.refund(c, deal, NOW)  # delivered: no refund after release


def test_release_requires_hold(env):
    db, fake, deal, s = env
    with db.tx() as c:
        with pytest.raises(ValueError, match='Conflicting settlement operation'):
            s.release(c, deal, NOW)


def test_refund_reverses_transfer(env):
    db, fake, deal, s = env
    _hold(db, s, deal)
    with db.tx() as c:
        r = s.refund(c, deal, NOW)
    assert r['status'] == 'REFUNDED'
    (_, _, params, options), = fake.calls_for('refunds')
    assert params['reverse_transfer'] is True and params['refund_application_fee'] is True
    assert options['idempotency_key'] == 'refund:deal:d1'
    with db.tx() as c:
        assert s.status(c, 'd1') == 'REFUNDED'
        assert s.refund(c, deal, NOW) == r
    assert len(fake.calls_for('refunds')) == 1


def test_store_payees_seeded_once():
    from marketplace.db import isolated_database
    from marketplace.payments.settlement_stripe import PAYEE_NAMES, seed_payees, store_payee
    if not os.environ.get('DATABASE_URL'):
        pytest.skip('needs DATABASE_URL')
    assert PAYEE_NAMES == {'zepto': 'Zepto (sandbox stand-in)', 'instamart': 'Instamart (sandbox stand-in)',
                           'shopify': 'Shopify stores (sandbox stand-in)'}
    with isolated_database() as db:
        fake = FakeStripe()
        ids = seed_payees(db, fake, payout_mode='connect')
        assert seed_payees(db, fake, payout_mode='connect') == ids and len(set(ids.values())) == 3
        assert len(fake.calls_for('accounts')) == 3
        for provider, name in PAYEE_NAMES.items():
            assert store_payee(provider, db=db, client=fake) == ids[provider]
        calls = {c[3]['idempotency_key']: c[2] for c in fake.calls_for('accounts')}
        p = calls['payee:zepto']
        assert p['type'] == 'express' and p['business_profile']['name'] == 'Zepto (sandbox stand-in)'
        assert p['metadata']['stand_in'] == 'true' and p['metadata']['scout_env'] and p['metadata']['task_id'] == 'S3'
        with pytest.raises(ValueError):
            store_payee('amazon', db=db, client=fake)


def test_seed_script_refuses_live_key(monkeypatch):
    import importlib
    monkeypatch.setenv('STRIPE_SECRET_KEY', 'sk_live_abc')
    mod = importlib.import_module('scripts.stripe.seed_payees')
    with pytest.raises(RuntimeError, match='Stripe live keys are refused'):
        mod.main([])


@pytest.mark.skipif(not (os.environ.get('SCOUT_LIVE_STRIPE') == '1' and os.environ.get('STRIPE_SECRET_KEY')),
                    reason='opt-in: SCOUT_LIVE_STRIPE=1 and STRIPE_SECRET_KEY')
def test_live_sandbox_seller_charge():
    from marketplace.db import isolated_database
    from marketplace.payments.settlement_stripe import StripeSettlement
    from marketplace.payments.wallet import StripeAgentWallet
    client = stripe_client()
    cus = client.v1.customers.create(params={'metadata': {'scout_env': 'hackathon-sandbox', 'task_id': 'S3'}})
    client.v1.payment_methods.attach('pm_card_visa', params={'customer': cus.id})
    client.v1.customers.update(cus.id, params={'invoice_settings': {'default_payment_method': 'pm_card_visa'}})
    with isolated_database() as db:
        deal = _seed_deal(db, deal_id='live-' + uuid.uuid4().hex[:8])
        with db.tx() as c:
            c.execute("UPDATE buyer_agents SET stripe_customer_id=? WHERE buyer_id='b1'", (cus.id,))
        # Pinned: the India sandbox supports only ledger-mode platform charges (no Connect).
        s = StripeSettlement(db, StripeAgentWallet(db, client, inr_per_usd=RATE, enforce_balance=False,
                                                   payout_mode='ledger'))
        with db.tx() as c:
            assert s.hold(c, deal, NOW)['status'] == 'HELD'
        with db.tx() as c:
            assert s.refund(c, deal, NOW)['status'] == 'REFUNDED'


def _forget_idempotency(fake):
    fake.idem.clear()  # simulates the 24h idempotency window passing


def test_rollback_after_charge_does_not_double_charge(env):
    db, fake, deal, s = env
    with pytest.raises(RuntimeError, match='boom'):
        with db.tx() as c:
            s.hold(c, deal, NOW)
            raise RuntimeError('boom')  # deal tx rolls back after Stripe succeeded
    with db.tx() as c:
        assert s.status(c, 'd1') == 'NONE'
    _forget_idempotency(fake)
    r = _hold(db, s, deal)
    assert r['status'] == 'HELD'
    assert len(fake.calls_for('payment_intents')) == 1
    with db.tx() as c:
        assert c.one('SELECT status FROM agent_payments WHERE approval_id=?', ('deal:d1',))['status'] == 'succeeded'


def test_rollback_after_account_create_reuses_account(env):
    db, fake, deal, s = env
    with pytest.raises(RuntimeError, match='boom'):
        with db.tx() as c:
            s.hold(c, deal, NOW)
            raise RuntimeError('boom')
    _forget_idempotency(fake)
    _hold(db, s, deal)
    assert len(fake.calls_for('accounts')) == 1
    with db.tx() as c:
        assert c.one("SELECT stripe_account_id FROM agents WHERE agent_id='s1'")['stripe_account_id'] == \
            c.one("SELECT object_id FROM stripe_objects WHERE key='acct:s1'")['object_id']

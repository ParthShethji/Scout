import os
import uuid
from decimal import Decimal

import pytest

from checks._fake_stripe import FakeStripe
from marketplace.core.contracts import AgentPayment
from marketplace.payments.stripe_client import stripe_client

RATE = Decimal('85')


def _db_with_buyer(db, bid='b1', cus='cus_1'):
    with db.tx() as conn:
        conn.execute('INSERT INTO buyer_agents(buyer_id,name,taste_profile,stripe_customer_id) VALUES(?,?,?::jsonb,?)',
                     (bid, 'Buyer', '{}', cus))


def _wallet(db, fake):
    from marketplace.payments.wallet import StripeAgentWallet
    # Connect payout path (USD, destination charges), selected explicitly; ledger mode: test_p_ledger_payouts.py.
    return StripeAgentWallet(db, fake, inr_per_usd=RATE, enforce_balance=False, payout_mode='connect')


def _pay(w, approval='ap1', paise=184000, merchant='Cake Co', acct=None, fee_bps=500, **kw):
    return w.pay(buyer_id='b1', approval_id=approval, amount_paise=paise, merchant=merchant,
                 merchant_account_id=acct, fee_bps=fee_bps, **kw)


@pytest.fixture
def env():
    from marketplace.db import isolated_database
    if not os.environ.get('DATABASE_URL'):
        pytest.skip('needs DATABASE_URL')
    with isolated_database() as db:
        _db_with_buyer(db)
        fake = FakeStripe()
        yield db, fake, _wallet(db, fake)


def test_pay_charges_exact_amount_once(env):
    db, fake, w = env
    p = _pay(w, task_id='t1')
    assert isinstance(p, AgentPayment) and p.status == 'succeeded'
    assert p.amount_paise == 184000 and p.amount_cents == 2165 and p.fee_cents == 0 and p.merchant_account_id is None
    (_, _, params, options), = fake.calls_for('payment_intents')
    assert params['amount'] == 2165 and params['currency'] == 'usd'
    assert params['customer'] == 'cus_1' and params['payment_method'] == 'pm_card_visa'
    assert params['confirm'] is True and params['off_session'] is True and params['capture_method'] == 'automatic'
    assert 'transfer_data' not in params and 'application_fee_amount' not in params
    assert params['metadata']['approval_id'] == 'ap1' and params['metadata']['merchant'] == 'Cake Co'
    assert params['metadata']['task_id'] == 't1' and params['metadata']['scout_env']
    assert options['idempotency_key'] == 'pay:ap1'
    with db.tx() as conn:
        row = conn.one('SELECT * FROM agent_payments WHERE approval_id=?', ('ap1',))
    assert row['payment_intent_id'] == p.payment_intent_id and row['amount_cents'] == 2165 and row['status'] == 'succeeded'


def test_pay_idempotent_per_approval(env):
    db, fake, w = env
    a, b = _pay(w), _pay(w)
    assert a == b
    assert len(fake.calls_for('payment_intents')) == 1


def test_pay_to_connect_destination_with_fee(env):
    db, fake, w = env
    p = _pay(w, acct='acct_s1', fee_bps=500)
    assert p.amount_cents == 2165 and p.fee_cents == 109 and p.merchant_account_id == 'acct_s1'
    params = fake.calls_for('payment_intents')[0][2]
    assert params['transfer_data'] == {'destination': 'acct_s1'} and params['application_fee_amount'] == 109


def test_declined_card_returns_declined(env):
    db, fake, w = env
    fake.payment_methods['cus_1'] = 'pm_card_chargeDeclined'
    p = _pay(w, acct='acct_s1')
    assert p.status == 'declined' and p.decline_reason == 'generic_decline' and p.fee_cents == 0
    assert _pay(w) == p and len(fake.calls_for('payment_intents')) == 1


def test_refund_reverses_transfer_and_fee(env):
    db, fake, w = env
    p = _pay(w, acct='acct_s1')
    r = w.refund(p)
    assert r.status == 'refunded' and r.payment_intent_id == p.payment_intent_id
    (_, _, params, options), = fake.calls_for('refunds')
    assert params['payment_intent'] == p.payment_intent_id
    assert params['reverse_transfer'] is True and params['refund_application_fee'] is True
    assert options['idempotency_key'] == 'refund:ap1'
    with db.tx() as conn:
        row = conn.one('SELECT status, refunded_at FROM agent_payments WHERE approval_id=?', ('ap1',))
    assert row['status'] == 'refunded' and row['refunded_at'] is not None
    assert _pay(w).status == 'refunded'


def test_refund_platform_charge_has_no_reversal(env):
    db, fake, w = env
    w.refund(_pay(w))
    params = fake.calls_for('refunds')[0][2]
    assert 'reverse_transfer' not in params and 'refund_application_fee' not in params


def test_missing_payment_method_raises(env):
    db, fake, w = env
    fake.payment_methods['cus_1'] = None
    with pytest.raises(ValueError, match='payment method'):
        _pay(w)
    assert not fake.calls_for('payment_intents')


def test_decline_code_read_from_error_object(env):
    db, fake, w = env
    fake.payment_methods['cus_1'] = 'pm_card_chargeDeclined'
    p = _pay(w)
    assert p.decline_reason == 'generic_decline' and p.payment_intent_id == 'pi_fake_declined'


def test_non_succeeded_intent_recorded_as_declined(env):
    db, fake, w = env
    fake.intent_status = 'requires_payment_method'
    p = _pay(w, acct='acct_s1')
    assert p.status == 'declined' and p.decline_reason == 'requires_payment_method' and p.fee_cents == 0
    assert not fake.calls_for('payment_intents', 'cancel')
    assert _pay(w) == p


def test_requires_action_cancels_intent(env):
    db, fake, w = env
    fake.intent_status = 'requires_action'
    p = _pay(w, acct='acct_s1')
    assert p.status == 'declined' and p.decline_reason == 'requires_action' and p.fee_cents == 0
    assert fake.calls_for('payment_intents', 'cancel')[0][2] == p.payment_intent_id
    with db.tx() as conn:
        row = conn.one('SELECT status, fee_cents FROM agent_payments WHERE approval_id=?', ('ap1',))
    assert row['status'] == 'declined' and row['fee_cents'] == 0
    assert _pay(w, acct='acct_s1') == p and len(fake.calls_for('payment_intents')) == 1


def test_processing_stores_nothing_then_reconciles(env):
    db, fake, w = env
    fake.intent_status = 'processing'
    with pytest.raises(ValueError, match='payment processing, reconcile via webhook'):
        _pay(w, acct='acct_s1')
    with db.tx() as conn:
        assert conn.one('SELECT 1 AS x FROM agent_payments WHERE approval_id=?', ('ap1',)) is None
    # the PI later succeeds; the idempotent replay returns the stale 'processing' object, retrieve tells the truth
    fake.retrieve_status['pi_fake1'] = 'succeeded'
    p = _pay(w, acct='acct_s1')
    assert p.status == 'succeeded' and p.payment_intent_id == 'pi_fake1' and p.fee_cents == 109
    assert w.refund(p).status == 'refunded'


def test_pending_pi_id_prevents_second_create(env):
    db, fake, w = env
    fake.intent_status = 'processing'
    with pytest.raises(ValueError, match='payment processing'):
        _pay(w)
    with db.tx() as conn:
        assert conn.one('SELECT object_id FROM stripe_objects WHERE key=?', ('pi:ap1',))['object_id'] == 'pi_fake1'
    fake.idem.clear()  # the 24h idempotency key expired: a second create would make a new PI
    fake.retrieve_status['pi_fake1'] = 'succeeded'
    p = _pay(w)
    assert p.status == 'succeeded' and p.payment_intent_id == 'pi_fake1'
    assert len(fake.calls_for('payment_intents')) == 1


def test_processing_twice_raises_again_without_row(env):
    db, fake, w = env
    fake.intent_status = 'processing'
    for _ in range(2):
        with pytest.raises(ValueError, match='payment processing, reconcile via webhook'):
            _pay(w)
    with db.tx() as conn:
        assert conn.one('SELECT 1 AS x FROM agent_payments WHERE approval_id=?', ('ap1',)) is None
    assert len(fake.calls_for('payment_intents')) == 1


def test_cancel_fails_because_succeeded_records_paid(env, monkeypatch):
    import stripe
    db, fake, w = env
    fake.intent_status = 'requires_action'

    def boom(obj_id, params=None, options=None):
        fake.calls.append(('payment_intents', 'cancel', obj_id, None))
        fake.retrieve_status[obj_id] = 'succeeded'  # it succeeded meanwhile
        raise stripe.InvalidRequestError('cannot cancel a succeeded intent', 'id')
    monkeypatch.setattr(fake.v1.payment_intents, 'cancel', boom)
    p = _pay(w, acct='acct_s1')
    assert p.status == 'succeeded' and p.decline_reason is None and p.fee_cents == 109
    assert w.refund(p).status == 'refunded'


def test_409_stripe_error_treated_as_in_progress(env, monkeypatch):
    import marketplace.payments.wallet as wmod
    db, fake, w = env
    fake.conflicts, fake.conflict_as_409 = 99, True
    sleeps = []
    monkeypatch.setattr(wmod, '_sleep', sleeps.append)
    with pytest.raises(ValueError, match='payment in progress'):
        _pay(w)
    assert sleeps == [0.5, 0.5, 0.5]


def test_concurrent_in_flight_waits_for_stored_row(env, monkeypatch):
    import marketplace.payments.wallet as wmod
    db, fake, w = env
    fake.conflicts = 1
    other = []

    def fake_sleep(_):
        # the racing caller finishes and stores its row while we wait
        fake.conflicts = 0
        other.append(_pay(w))
    monkeypatch.setattr(wmod, '_sleep', fake_sleep)
    p = _pay(w)
    assert p.status == 'succeeded' and p == other[0]


def test_concurrent_in_flight_gives_up(env, monkeypatch):
    import marketplace.payments.wallet as wmod
    db, fake, w = env
    fake.conflicts = 99
    sleeps = []
    monkeypatch.setattr(wmod, '_sleep', sleeps.append)
    with pytest.raises(ValueError, match='payment in progress'):
        _pay(w)
    assert sleeps == [0.5, 0.5, 0.5]


def test_refund_requires_stored_succeeded_payment(env):
    db, fake, w = env
    ghost = AgentPayment(payment_intent_id='pi_x', approval_id='nope', merchant='m', merchant_account_id=None,
                         amount_cents=1, amount_paise=1, fee_cents=0, status='succeeded')
    with pytest.raises(ValueError):
        w.refund(ghost)
    fake.payment_methods['cus_1'] = 'pm_card_chargeDeclined'
    declined = _pay(w, approval='ap2')
    with pytest.raises(ValueError):
        w.refund(declined)
    assert not fake.calls_for('refunds')


def test_refund_params_come_from_stored_row(env):
    db, fake, w = env
    p = _pay(w, acct='acct_s1')
    forged = p.model_copy(update={'payment_intent_id': 'pi_other', 'merchant_account_id': None})
    w.refund(forged)
    params = fake.calls_for('refunds')[0][2]
    assert params['payment_intent'] == p.payment_intent_id and params['reverse_transfer'] is True


@pytest.mark.parametrize('kw', [{'paise': 0}, {'paise': -5}, {'fee_bps': -1}, {'fee_bps': 10001}])
def test_invalid_amount_or_fee_rejected(env, kw):
    db, fake, w = env
    with pytest.raises(ValueError):
        _pay(w, **kw)
    assert not fake.calls


def test_replay_with_different_payment_rejected(env):
    db, fake, w = env
    _pay(w)
    with pytest.raises(ValueError, match='approval already used for a different payment'):
        _pay(w, paise=999900)
    with pytest.raises(ValueError, match='approval already used for a different payment'):
        _pay(w, merchant='Other')
    with pytest.raises(ValueError, match='approval already used for a different payment'):
        w.pay(buyer_id='b2', approval_id='ap1', amount_paise=184000, merchant='Cake Co',
              merchant_account_id=None, fee_bps=500)


@pytest.mark.skipif(not (os.environ.get('SCOUT_LIVE_STRIPE') == '1' and os.environ.get('STRIPE_SECRET_KEY')),
                    reason='opt-in: SCOUT_LIVE_STRIPE=1 and STRIPE_SECRET_KEY')
def test_live_sandbox_pay_and_refund():
    from marketplace.db import isolated_database
    from marketplace.payments.wallet import StripeAgentWallet
    client = stripe_client()
    cus = client.v1.customers.create(params={'metadata': {'scout_env': 'hackathon-sandbox', 'task_id': 'S2'}})
    client.v1.payment_methods.attach('pm_card_visa', params={'customer': cus.id})
    client.v1.customers.update(cus.id, params={'invoice_settings': {'default_payment_method': 'pm_card_visa'}})
    with isolated_database() as db:
        _db_with_buyer(db, 'b1', cus.id)
        # Pinned: the India sandbox supports only ledger-mode platform charges (no Connect).
        w = StripeAgentWallet(db, client, inr_per_usd=RATE, enforce_balance=False, payout_mode='ledger')
        p = w.pay(buyer_id='b1', approval_id='live-' + uuid.uuid4().hex[:8], amount_paise=184000,
                  merchant='Live', merchant_account_id=None, fee_bps=0, task_id='S2')
        assert p.status == 'succeeded' and p.payment_intent_id.startswith('pi_')
        assert w.refund(p).status == 'refunded'


ADDRESS = {'line1': '1 MG Road', 'city': 'Bengaluru', 'postal_code': '560001', 'state': 'KA', 'country': 'IN'}


def test_card_gets_customer_billing_details_before_charge(env):
    db, fake, w = env
    fake.customer_details['cus_1'] = {'name': 'Asha Rao', 'address': ADDRESS}
    assert _pay(w).status == 'succeeded'
    (params, pm), = [(c[2], c[3]) for c in fake.calls if c[:2] == ('payment_methods', 'update')]
    assert pm == 'pm_card_visa' and params['billing_details'] == {'name': 'Asha Rao', 'address': ADDRESS}
    (_, _, created, _), = fake.calls_for('payment_intents')
    assert created['shipping'] == {'name': 'Asha Rao', 'address': ADDRESS}
    _pay(w, approval='ap2')  # the card already has an address: no second update
    assert len([c for c in fake.calls if c[:2] == ('payment_methods', 'update')]) == 1


def test_failed_pi_is_reconfirmed_not_recreated(env):
    db, fake, w = env
    fake.intent_status = 'requires_payment_method'  # e.g. Stripe refused the first attempt (missing address)
    assert _pay(w).status == 'declined'
    with db.tx() as c:  # the caller's transaction rolled back the payment row; the pi: record is durable
        c.execute("DELETE FROM agent_payments WHERE approval_id='ap1'")
        c.execute("DELETE FROM stripe_objects WHERE key='decline:ap1'")
    p = _pay(w)
    assert p.status == 'succeeded'
    assert len(fake.calls_for('payment_intents')) == 1  # never a second PaymentIntent
    assert len(fake.calls_for('payment_intents', 'confirm')) == 1


def test_unrecorded_pi_found_by_approval_id(env):
    import stripe
    db, fake, w = env
    pis = fake.v1.payment_intents
    pis.objs['pi_lost'] = {'id': 'pi_lost', 'object': 'payment_intent', 'amount': 2165, 'currency': 'usd',
                           'customer': 'cus_1', 'status': 'requires_payment_method',
                           'metadata': {'approval_id': 'ap1'}}
    fake.create_error = stripe.IdempotencyError('Keys for idempotent requests can only be used with the same '
                                                'parameters they were first used with.', http_status=400)
    p = _pay(w)
    assert p.status == 'succeeded' and p.payment_intent_id == 'pi_lost'
    assert fake.calls_for('payment_intents', 'confirm')[0][2] == 'pi_lost'
    with db.tx() as c:
        assert c.one("SELECT object_id FROM stripe_objects WHERE key='pi:ap1'")['object_id'] == 'pi_lost'


def test_unrecorded_pi_with_other_amount_is_not_used(env):
    import stripe
    db, fake, w = env
    fake.v1.payment_intents.objs['pi_other'] = {'id': 'pi_other', 'amount': 999, 'currency': 'usd', 'customer': 'cus_1',
                                                'status': 'requires_payment_method', 'metadata': {'approval_id': 'ap1'}}
    fake.create_error = stripe.IdempotencyError('same parameters', http_status=400)
    with pytest.raises(ValueError, match='payment in progress'):
        _pay(w)
    assert fake.calls_for('payment_intents', 'confirm') == []

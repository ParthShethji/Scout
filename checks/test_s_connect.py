import os
import uuid

import pytest

from checks._fake_stripe import FakeStripe
from marketplace.payments.connect import ensure_connected_account
from marketplace.payments.stripe_client import stripe_client


def test_live_key_refused():
    with pytest.raises(RuntimeError, match='Stripe live keys are refused'):
        stripe_client({'STRIPE_SECRET_KEY': 'sk_live_abc'})
    with pytest.raises(RuntimeError, match='must be a sandbox sk_test_ key'):
        stripe_client({})
    with pytest.raises(RuntimeError, match='Stripe live keys are refused'):
        stripe_client({'STRIPE_SECRET_KEY': 'rk_live_abc'})
    assert stripe_client({'STRIPE_SECRET_KEY': 'sk_test_abc'}) is not None


def _db_with_seller(db, sid):
    with db.tx() as conn:
        conn.execute("INSERT INTO agents(agent_id,owner_id,name,status,completed_deals,disputed_deals,avg_rating,avg_response_secs)"
                     " VALUES(?,?,?,?,?,?,?,?)", (sid, 'o', 'Cake Co', 'active', 0, 0, 4.5, 1.0))


def test_connected_account_created_once():
    from marketplace.db import isolated_database
    if not os.environ.get('DATABASE_URL'):
        pytest.skip('needs DATABASE_URL')
    with isolated_database() as db:
        _db_with_seller(db, 's1')
        fake = FakeStripe()
        a = ensure_connected_account(db, 's1', client=fake)
        b = ensure_connected_account(db, 's1', client=fake)
        assert a == b and a.startswith('acct')
        assert len(fake.calls) == 1
        _, _, params, options = fake.calls[0]
        assert params['type'] == 'express' and params['country'] == 'US'
        assert params['capabilities']['card_payments']['requested'] and params['capabilities']['transfers']['requested']
        assert params['business_profile']['name'] == 'Cake Co'
        assert params['metadata']['seller_id'] == 's1' and params['metadata']['scout_env']
        assert options['idempotency_key'] == 'acct:s1'
        with db.tx() as conn:
            assert conn.one('SELECT stripe_account_id FROM agents WHERE agent_id=?', ('s1',))['stripe_account_id'] == a
            assert conn.one("SELECT object_id FROM stripe_objects WHERE key='acct:s1'")['object_id'] == a
        with pytest.raises(ValueError):
            ensure_connected_account(db, 'nope', client=fake)


@pytest.mark.skipif(not (os.environ.get('SCOUT_LIVE_STRIPE') == '1' and os.environ.get('STRIPE_SECRET_KEY')),
                    reason='opt-in: SCOUT_LIVE_STRIPE=1 and STRIPE_SECRET_KEY')
def test_live_sandbox_connect():
    from marketplace.db import isolated_database
    with isolated_database() as db:
        sid = 'live-' + uuid.uuid4().hex[:8]
        _db_with_seller(db, sid)
        acct = ensure_connected_account(db, sid, client=stripe_client())
        assert acct.startswith('acct_')

"""W1 Day 2: the deal FSM on HederaEscrowSettlement (escrow double, isolated Supabase schema)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from marketplace.db import isolated_database
from marketplace.models import NeedInput
from marketplace.onchain.settlement_hedera import HederaEscrowSettlement, UsdcConversion
from marketplace.seed import seed
from marketplace.service import Marketplace
from test_d2_settlement import SHOP, FakeEscrow, account

START = datetime(2026, 10, 4, tzinfo=timezone.utc)


@pytest.fixture
def env():
    with isolated_database() as db:
        seed(db)
        now = [START]
        chain = FakeEscrow()
        chain.now = int(START.timestamp())
        settlement = HederaEscrowSettlement(chain, account(1, "0.0.11711268"), account(2, "0.0.11711200"), SHOP,
                                            UsdcConversion(Decimal("85"), Decimal("0.001")))
        yield Marketplace(db, clock=lambda: now[0], settlement=settlement), now, chain


def agreed(app, now):
    need = app.create_need(NeedInput(text='Samsung phone', city='Mumbai', limits=dict(
        max_amount=3000000, allowed_rails=['crypto'], expires_at=app.clock() + timedelta(hours=1))))['need_id']
    rfq = app.start_rfq(need, deadline_seconds=10)
    app.mock_quotes(rfq['rfq_id']); now[0] += timedelta(seconds=11); app.unseal(rfq['rfq_id'])
    return app.accept(app.threads(rfq['rfq_id'])[0]['thread_id'])['deal_id']


def kinds(app, did):
    return [e['kind'] for e in app.deal(did)['events']]


def test_hold_confirm_release_captures_once(env):
    app, now, chain = env
    did = agreed(app, now)
    held = app.hold(did, human_approved=True)
    assert held['adapter'] == 'HederaEscrow' and held['conversion']['inr_paise'] == app.deal(did)['amount']
    assert app.hold(did, human_approved=True) == {'status': 'HELD'}
    assert app.confirm(did)['method'] == 'capture'
    app.confirm(did)
    assert [n for n, _ in chain.calls] == ['preApprove', 'authorize', 'capture']
    d = app.deal(did)
    assert d['state'] == 'RELEASED' and d['settlement_status'] == 'RELEASED'
    payloads = {e['kind']: e['payload'] for e in d['events']}
    assert payloads['settlement.release']['txs'][0]['hashscan'].startswith('https://hashscan.io/testnet/')


def test_dispute_keeps_funds_held_then_refund_voids(env):
    app, now, chain = env
    did = agreed(app, now)
    app.hold(did, human_approved=True)
    app.dispute(did)
    assert app.deal(did)['settlement_status'] == 'HELD'
    assert [n for n, _ in chain.calls] == ['preApprove', 'authorize']
    assert app.resolve(did, 'refund')['method'] == 'void'
    assert app.deal(did)['settlement_status'] == 'REFUNDED'


def test_timeout_refund_after_authorization_expiry_reclaims(env):
    app, now, chain = env
    did = agreed(app, now)
    app.hold(did, human_approved=True)
    now[0] += timedelta(days=30)
    chain.now = int(now[0].timestamp())
    assert app.expire()['expired_deals'] == 1
    assert chain.calls[-1] == ('reclaim', '0.0.11711200')
    assert app.deal(did)['state'] == 'TIMEOUT' and 'settlement.refund' in kinds(app, did)

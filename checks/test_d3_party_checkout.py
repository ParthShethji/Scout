"""Day 3 'done when': planner -> cake deal + Zepto cart -> ONE approval -> escrow hold + dry-run receipt.

Offline: mock ledger, fake seller verifier, Zepto HTTP double, temporary Supabase schema.
"""
import asyncio
from datetime import datetime, timedelta, timezone

import pytest

pytest.importorskip('cryptography')

from checks.test_d3_zepto_fill import party_setup
from commerce.discovery.providers import ProviderError
from marketplace.approvals import ApprovalMismatch, ApprovalRequired, ApprovalService, PaymentModeRefused
from marketplace.db import isolated_database
from marketplace.models import NeedInput
from marketplace.onboarding import DEMO_BUYER_ID, OnboardingService, seed_demo_user
from marketplace.party_api import PartyService
from marketplace.party_checkout import PartyCheckout, zepto_lines
from marketplace.seed import seed
from marketplace.sellers.seed import CAKE_CATEGORY, seed_cake_shops
from marketplace.sellers.verification import fake_verifier
from marketplace.service import Marketplace
from marketplace.zepto_cart import ORDER_TOOLS

START = datetime(2026, 12, 3, 6, 30, tzinfo=timezone.utc)
REQUEST = "Riya's birthday party on Saturday for 15 guests in Bengaluru, with decorations and snacks"


def cake_deal(db, market, plan, now):
    cake = plan.cake_request()
    attrs = {k: str(cake[k]) for k in ('guests', 'message', 'delivery_date', 'delivery_window')}
    need_id = market.create_need(NeedInput(
        buyer_id=DEMO_BUYER_ID, text='Custom birthday cake for the party', city='Bengaluru',
        category_path=CAKE_CATEGORY, attributes=attrs, local_only=True,
        hard_attributes={'eggless': str(cake['eggless']).lower(), 'flavour': cake['flavour']},
        limits=dict(max_amount=300000, allowed_rails=['crypto'], expires_at=START + timedelta(days=3))))['need_id']
    rfq = market.start_rfq(need_id, deadline_seconds=10, min_quotes=1)
    market.mock_quotes(rfq['rfq_id']); now[0] += timedelta(seconds=11)
    market.unseal(rfq['rfq_id'])
    thread_id = market.threads(rfq['rfq_id'])[0]['thread_id']
    for _ in range(3):
        now[0] += timedelta(seconds=1); market.negotiate(thread_id)
    return market.accept(thread_id)['deal_id']


@pytest.fixture
def party():
    with isolated_database() as db:
        seed(db); seed_cake_shops(db)
        now = [START]
        clock = lambda: now[0]
        seed_demo_user(OnboardingService(db, clock=clock))
        plan = PartyService(db, clock).create(DEMO_BUYER_ID, REQUEST, honoree='Riya')
        approvals = ApprovalService(db, env={})
        market = Marketplace(db, clock=clock, seller_verifier=fake_verifier({'crumbs'}), approvals=approvals)
        deal_id = cake_deal(db, market, plan, now)
        _, double, cart, filler = party_setup()
        summary = asyncio.run(filler.fill('alice', zepto_lines(plan)))
        yield dict(db=db, now=now, plan=plan, market=market, approvals=approvals, deal_id=deal_id,
                   double=double, cart=cart, summary=summary, checkout=PartyCheckout(market, approvals, clock))


def test_one_approval_holds_the_cake_and_produces_a_dry_run_receipt(party):
    p = party
    assert p['summary']['subtotal_paise'] > 0 and p['summary']['items']
    live = asyncio.run(p['cart'].view('alice'))
    req = p['checkout'].request(p['plan'].party_id, p['deal_id'], live)
    assert req['status'] == 'pending' and {c['scope'] for c in req['components']} == {'cake_deal', 'zepto_cart'}
    approved = p['approvals'].approve(req['request_id'], p['now'][0])  # the single human click
    assert approved['status'] == 'approved'

    out = asyncio.run(p['checkout'].execute(p['plan'].party_id, p['deal_id'], p['cart'], 'alice'))
    assert p['market'].deal(p['deal_id'])['state'] == 'HELD'
    assert out['zepto']['order_placed'] is False and out['zepto']['mode'] == 'test'
    assert out['zepto']['subtotal_paise'] == live['subtotal_paise']
    assert not ORDER_TOOLS & set(p['double'].names())
    with p['db'].tx() as c:
        kinds = [r['kind'] for r in c.all('SELECT kind FROM events WHERE kind LIKE ?', ('approval.%',))]
    assert kinds.count('approval.consumed') == 2


def test_no_hold_and_no_receipt_without_an_approval(party):
    p = party
    with pytest.raises(ApprovalRequired):
        asyncio.run(p['checkout'].execute(p['plan'].party_id, p['deal_id'], p['cart'], 'alice'))
    with pytest.raises(ApprovalRequired):
        p['market'].hold(p['deal_id'], party_id=p['plan'].party_id)
    with pytest.raises(ValueError):
        p['market'].hold(p['deal_id'])  # no party: refused before any settlement
    assert p['market'].deal(p['deal_id'])['state'] == 'AGREED'


def test_cart_changed_after_approval_stops_both(party):
    p = party
    live = asyncio.run(p['cart'].view('alice'))
    req = p['checkout'].request(p['plan'].party_id, p['deal_id'], live)
    p['approvals'].approve(req['request_id'], p['now'][0])
    first = live['items'][0]
    asyncio.run(p['cart'].update('alice', [dict(product_variant_id=first['product_variant_id'],
                                                store_product_id=first['store_product_id'],
                                                quantity=first['quantity'] + 1)]))
    with pytest.raises(ApprovalMismatch):
        asyncio.run(p['checkout'].execute(p['plan'].party_id, p['deal_id'], p['cart'], 'alice'))
    assert p['market'].deal(p['deal_id'])['state'] == 'AGREED'


def test_real_mode_cannot_run_from_ci(party):
    p = party
    ci = ApprovalService(p['db'], env={'CI': 'true'})
    live = asyncio.run(p['cart'].view('alice'))
    comps = p['checkout'].components(p['deal_id'], live)
    with pytest.raises(PaymentModeRefused):
        ci.request(p['plan'].party_id, None, comps, p['now'][0], payment_mode='real', run_id='run-1')
    from marketplace.zepto_order_gate import execute
    with pytest.raises(ProviderError):
        asyncio.run(execute(p['plan'].party_id, p['cart'], ci, 'real', owner='alice', env={'CI': 'true'}))

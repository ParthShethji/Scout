"""Gaps closed after Day 2: RFQ quotes bought over x402, and simulated sellers settle at ₹2,050 by default."""
from datetime import datetime, timedelta, timezone

import pytest

from marketplace.db import isolated_database, loads
from marketplace.models import NeedInput
from marketplace.onboarding import DEMO_BUYER_ID, OnboardingService, seed_demo_user
from marketplace.seed import seed
from marketplace.sellers import quote_provider
from marketplace.sellers.seed import CAKE_CATEGORY, seed_cake_shops
from marketplace.sellers.verification import fake_verifier
from marketplace.service import Marketplace

START = datetime(2026, 12, 3, 6, 30, tzinfo=timezone.utc)
CAKE = {'guests': '15', 'message': 'Happy Birthday Riya', 'delivery_date': '2026-12-05',
        'delivery_window': '16:00-18:00'}
PAID_TX = '0.0.7162784@1796290000.000000001'


def run_to_deal(fetcher=None):
    with isolated_database() as db:
        seed(db); seed_cake_shops(db)
        now = [START]
        seed_demo_user(OnboardingService(db, clock=lambda: now[0]))
        # No negotiator passed: the API default. Simulated sellers must still settle at ₹2,050.
        app = Marketplace(db, clock=lambda: now[0], seller_verifier=fake_verifier({206}), quote_fetcher=fetcher)
        need_id = app.create_need(NeedInput(
            buyer_id=DEMO_BUYER_ID, text='Custom birthday cake for the party', city='Bengaluru',
            category_path=CAKE_CATEGORY, attributes=dict(CAKE), local_only=True,
            hard_attributes={'eggless': 'true', 'flavour': 'chocolate'},
            limits=dict(max_amount=300000, allowed_rails=['crypto'], expires_at=START + timedelta(days=3))))['need_id']
        rfq = app.start_rfq(need_id, deadline_seconds=10, min_quotes=1)
        app.mock_quotes(rfq['rfq_id']); now[0] += timedelta(seconds=11)
        app.unseal(rfq['rfq_id'])
        thread_id = app.threads(rfq['rfq_id'])[0]['thread_id']
        for _ in range(3):
            now[0] += timedelta(seconds=1); app.negotiate(thread_id)
        deal = app.deal(app.accept(thread_id)['deal_id'])
        with db.tx() as c:
            paid = [loads(r['payload']) for r in c.all("SELECT payload FROM events WHERE kind='quote.paid'")]
        return deal, paid


def test_default_negotiator_reaches_2050_with_simulated_seller():
    deal, paid = run_to_deal()
    assert deal['amount'] == 205000 and paid == []


def test_rfq_quote_is_bought_over_x402_and_recorded():
    calls = []

    def fetcher(seller_id, request):
        calls.append(seller_id)
        quote = quote_provider(seller_id, request, now=START, verifier=fake_verifier({206}))
        return {'quote': quote, 'payment': {'transaction_id': PAID_TX, 'usdc_units': 10000, 'network': 'hedera-testnet'}}

    deal, paid = run_to_deal(fetcher)
    assert calls == ['crumbs'] and deal['amount'] == 205000
    assert paid == [{'listing_id': 'crumbs-chocolate', 'transaction_id': PAID_TX, 'usdc_units': 10000,
                     'network': 'hedera-testnet'}]


def test_failed_paid_quote_means_no_offer():
    def fetcher(seller_id, request):
        raise RuntimeError('facilitator down')

    with pytest.raises(Exception):
        run_to_deal(fetcher)

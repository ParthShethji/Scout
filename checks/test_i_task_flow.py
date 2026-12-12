"""I1: the task flow on the new contracts, end to end over HTTP, offline.

Every lane runs with its existing fake: the planner, matcher and negotiators on a fake LLM (G), the real Zepto
adapter on the in-process Zepto double and the real Shopify UCP adapter on a fake store (C, plus a small in-memory
Instamart store), the real Stripe wallet, settlement and meter on the recording FakeStripe (S), the real guardrails
and taste store (A), and the TaskView shape the UI reads (F). No live Grok, Stripe, Zepto, Instamart or Shopify.
"""
import asyncio
import re
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import httpx
import pytest

pytest.importorskip('cryptography')

from fastapi import FastAPI
from fastapi.testclient import TestClient

from checks._fake_stripe import FakeStripe
from checks.test_c_shopify_ucp import PROFILE_URL, PUBLIC, Store
from checks.test_w5_zepto_cart import cart_setup
from marketplace.agents.matcher import MatchDraft
from marketplace.agents.negotiators import BuyerDraft, SellerDraft
from marketplace.agents.planner import DraftLine, PlanDraft
from marketplace.agents.taste import TasteDraft
from marketplace.commerce.shopify_ucp import CHECKOUT_TOOLS, ShopifyUcpProvider
from marketplace.commerce.zepto_adapter import ZeptoCartProvider
from marketplace.core.contracts import Cart, CartItem, paise_to_cents
from marketplace.db import isolated_database
from marketplace.onboarding import DEMO_ANSWERS, DEMO_BUYER_ID, OnboardingService, seed_demo_user
from marketplace.payments.billing import StripeUsageMeter, grant_credits
from marketplace.payments.settlement_stripe import StripeSettlement
from marketplace.payments.wallet import StripeAgentWallet
from marketplace.seed import seed
from marketplace.sellers.cake_menu import rupees
from marketplace.sellers.seed import seed_cake_shops
from marketplace.sellers.verification import fake_verifier
from marketplace.tasks import TaskService
from marketplace.tasks_api import tasks_router
from marketplace.zepto_cart import ORDER_TOOLS, cart_hash

START = datetime(2026, 12, 3, 6, 30, tzinfo=timezone.utc)
REQUEST = "Riya's birthday party on Saturday for 15 guests in Bengaluru: candles, milk, ghee and a chocolate cake"
BUYER = DEMO_BUYER_ID
CUSTOMER = 'cus_demo'
PRIVATE_KEY = re.compile(r'budget|cap|limit|floor|max|reserve|credit|balance|card|guardrail', re.I)
IM_CATALOG = {'birthday candles': [('im-candles', 'im-spin-candles', 'Candles 10 pack', 5000)],
              'milk': [('im-milk', 'im-spin-milk', 'Amul Taaza Milk 500 ml', 2750)]}


class FakeLLM:
    """One fake model for every lane-G call, dispatching on the schema it is asked for."""

    def __init__(self):
        self.calls = []

    def complete(self, schema, system, data):
        self.calls.append((schema.__name__, data))
        if schema is PlanDraft:
            return PlanDraft(lines=[DraftLine(phrase='birthday candles', tier='quick', quantity=1, category='decorations'),
                                    DraftLine(phrase='milk', tier='quick', quantity=1, category='dairy'),
                                    DraftLine(phrase='ghee', tier='ecommerce', quantity=1, category='grocery'),
                                    DraftLine(phrase='chocolate cake (eggless)', tier='local', quantity=1,
                                              category='cake')])
        if schema is MatchDraft:
            return MatchDraft(chosen_id=data['candidates'][0]['id'], reason='closest to what you asked for')
        if schema is BuyerDraft:
            return BuyerDraft(price=data['current_ask'] - 20000, message='Could you do a little better?')
        if schema is SellerDraft:
            return SellerDraft(price=data['current_ask'] - 10000, message='We can come down a bit.')
        if schema is TasteDraft:
            return TasteDraft(suggestions=[])
        raise AssertionError(schema)


class MemoryStore:
    """Minimal Instamart stand-in honouring the CartProvider contract: managed lines only, the user's untouched."""

    name = 'instamart'

    def __init__(self, catalog):
        self.catalog, self.cart, self.managed, self.searches = catalog, {}, {}, []

    async def search(self, owner, phrase, limit=10):
        self.searches.append(phrase)
        return [CartItem(provider='instamart', product_id=spin, variant_id=sku, title=title, unit_price_paise=price,
                         quantity=1, merchant='Instamart') for sku, spin, title, price in self.catalog.get(phrase, [])][:limit]

    async def set_items(self, owner, items):
        mine = self.managed.get(owner, set())
        for sku in [s for s in self.cart if s in mine]:
            del self.cart[sku]
        for i in items:
            self.cart[i.variant_id] = (i.product_id, i.title, i.unit_price_paise, i.quantity)
        self.managed[owner] = {i.variant_id for i in items}
        return await self.view(owner)

    async def view(self, owner):
        mine = self.managed.get(owner, set())
        rows = [(sku, *v) for sku, v in sorted(self.cart.items()) if sku in mine]
        raw = dict(items=[dict(product_variant_id=s, store_product_id=p, quantity=q, unit_price_paise=u)
                          for s, p, _, u, q in rows], subtotal_paise=sum(u * q for *_, u, q in rows))
        items = [CartItem(provider='instamart', product_id=p, variant_id=s, title=t, unit_price_paise=u, quantity=q,
                          merchant='Instamart') for s, p, t, u, q in rows]
        return Cart(provider='instamart', items=items, subtotal_paise=raw['subtotal_paise'],
                    content_hash=cart_hash(raw))


def zepto_setup():
    conn, double, cart = cart_setup()
    conn.repository.mutate('alice', lambda b: b['provider_connections']['zepto'].update(
        delivery=dict(address_id='home', label='Home', city='Bengaluru', version='v1')))
    double.catalog[('pv-milk', 'sp-milk')] = ('Amul Taaza Milk 500 ml', 3000)
    double.search['milk'] = [('pv-milk', 'sp-milk')]
    return conn, double, cart


@contextmanager
def make_world(payout_mode):
    """The offline task-flow world; ``payout_mode`` ('connect' or 'ledger') is always chosen explicitly."""
    with isolated_database() as db:
        seed(db)
        seed_cake_shops(db)
        now = [START]
        clock = lambda: now[0]  # noqa: E731
        seed_demo_user(OnboardingService(db, clock=clock))
        with db.tx() as c:
            c.execute('UPDATE buyer_agents SET stripe_customer_id=? WHERE buyer_id=?', (CUSTOMER, BUYER))
        fake, llm = FakeStripe(), FakeLLM()
        zconn, zdouble, zcart = zepto_setup()
        instamart = MemoryStore(IM_CATALOG)
        shop = Store()
        transport = httpx.MockTransport(shop.handler)
        wallet = StripeAgentWallet(db, fake, inr_per_usd=Decimal('85'), enforce_balance=False,  # legacy: no top-up
                                   payout_mode=payout_mode)

        def providers():  # fresh adapter instances = a restarted server (no in-memory managed maps)
            return {'zepto': ZeptoCartProvider(zconn, transport=zdouble.transport(), connection_for=lambda u: 'alice'),
                    'instamart': instamart,
                    'shopify': ShopifyUcpProvider([shop.domain], transport=transport, agent_profile_url=PROFILE_URL,
                                                  resolver=PUBLIC)}

        def sleep(seconds):
            now[0] += timedelta(seconds=seconds)

        def service():
            return TaskService(db, llm=llm, providers=providers(), wallet=wallet,
                               settlement=StripeSettlement(db, wallet), meter=StripeUsageMeter(db, fake), clock=clock,
                               seller_verifier=fake_verifier({'crumbs'}), sleep=sleep, env={})

        def client(svc=None):
            app = FastAPI()
            app.include_router(tasks_router(db, service=svc or service()))
            return TestClient(app)

        yield SimpleNamespace(db=db, now=now, fake=fake, llm=llm, zdouble=zdouble, zcart=zcart, instamart=instamart,
                              shop=shop, service=service, client=client(), new_client=client)


@pytest.fixture
def world():
    # These tests cover the Connect payout path (destination charges, application fees); ledger mode is
    # covered by checks/test_p_ledger_payouts.py.
    with make_world('connect') as w:
        yield w


def ok(response, status=200):
    assert response.status_code == status, response.text
    return response.json()


def refused(response, status, code):
    assert response.status_code == status, response.text
    assert response.json()['detail']['code'] == code
    return response.json()['detail']


def give_credits(db, session='cs_test_starter'):
    with db.tx() as c:
        grant_credits(c, session_id=session, customer_id=CUSTOMER, pack='starter')


def meter_counts(fake):
    out = {}
    for _, _, params, _ in fake.calls_for('meter_events'):
        out[params['event_name']] = out.get(params['event_name'], 0) + 1
    return out


def keys(node):
    if isinstance(node, dict):
        for k, v in node.items():
            yield str(k)
            yield from keys(v)
    elif isinstance(node, list):
        for v in node:
            yield from keys(v)


def zepto_cart(w):
    return {pv: q for (pv, _), q in w.zdouble.cart.items()}


def test_groceries_and_local_deal_end_to_end(world):
    w = world
    give_credits(w.db)
    client = w.client
    view = ok(client.post('/api/tasks', json={'text': REQUEST}), 201)
    tid = view['task_id']
    # Plan from the model (G2); TaskView carries both `lines` and `groups` (F1).
    assert view['agent']['planner'] == 'model' and {'lines', 'groups', 'agent'} <= set(view)
    assert [(l['title'], l['tier']) for l in view['lines']] == [
        ('birthday candles', 'quick'), ('milk', 'quick'), ('ghee', 'ecommerce'), ('chocolate cake (eggless)', 'local')]
    cake = next(l['line_id'] for l in view['lines'] if l['tier'] == 'local')

    # Fill: each provider searched per line, matched, carted. Item-level compare across Zepto and Instamart.
    view = ok(client.post(f'/api/tasks/{tid}/cart/fill', json={}))
    assert zepto_cart(w) == {'pv-candles': 1, 'pv-milk': 1}
    assert set(w.instamart.cart) == {'im-candles', 'im-milk'}
    assert len(w.shop.carts) == 1 and 'create_cart' in w.shop.calls
    quick = view['groups'][1]
    assert quick['provider'] == 'zepto' and quick['cart']['subtotal_paise'] == 4500 + 3000
    assert {c['provider']: c['subtotal_paise'] for c in quick['cart']['compare']} == {'zepto': 7500, 'instamart': 7750}
    milk = next(p for l in quick['lines'] for p in l['picks'] if p['phrase'] == 'milk')
    assert milk['provider'] == 'zepto' and milk['reason'] == 'closest to what you asked for'
    assert milk['alternatives'] == [{'provider': 'instamart', 'title': 'Amul Taaza Milk 500 ml', 'unit_price_paise': 2750}]
    ghee = next(l for l in view['lines'] if l['title'] == 'ghee')
    assert ghee['provider'] == 'shopify' and ghee['unit_price_paise'] == 89900 and ghee['reason']

    # Local line: RFQ with Grok negotiators, then accept.
    view = ok(client.post(f'/api/tasks/{tid}/lines/{cake}/source'))
    assert view['groups'][0]['lines'][0]['status'] == 'negotiating'
    w.now[0] += timedelta(seconds=1)
    neg = ok(client.post(f'/api/tasks/{tid}/lines/{cake}/negotiate'))
    assert neg['messages'][-2]['text'] == 'Could you do a little better?'  # model words, code-checked price
    neg = ok(client.post(f'/api/tasks/{tid}/lines/{cake}/accept'))
    assert neg['status'] == 'agreed' and neg['deal_id']
    deal_amount = neg['agreed_paise']
    view = ok(client.get(f'/api/tasks/{tid}'))
    assert view['agent']['negotiator'] == 'model'

    # One approval over three components, each with its Stripe payment preview.
    view = ok(client.post(f'/api/tasks/{tid}/approval'))
    approval = view['approval']
    assert sorted(c['scope'] for c in approval['components']) == ['cake_deal', 'store:shopify', 'store:zepto']
    pay = {c['scope']: c['payment'] for c in approval['components']}
    assert pay['store:zepto'] == {'kind': 'store', 'payee': 'Zepto (sandbox stand-in)', 'amount_inr_paise': 7500,
                                  'amount_usd_cents': 88, 'fee_usd_cents': 5}
    assert pay['cake_deal']['kind'] == 'scout_seller' and pay['cake_deal']['payee'] == 'Crumbs & Co.'
    assert approval['total_paise'] == 7500 + 89900 + deal_amount
    refused(client.post(f'/api/tasks/{tid}/execute'), 409, 'approval_required')
    view = ok(client.post(f'/api/tasks/{tid}/approval/approve'))
    assert view['approval']['status'] == 'approved' and view['next_actions'] == ['execute']

    # Execute: three direct charges (Zepto stand-in, Shopify stand-in, cake seller), each with Scout's fee.
    view = ok(client.post(f'/api/tasks/{tid}/execute'))
    intents = [params for _, _, params, _ in w.fake.calls_for('payment_intents')]
    assert len(intents) == 3
    merchants = sorted(p['metadata']['merchant'] for p in intents)
    assert merchants == ['Crumbs & Co.', 'Shopify stores (sandbox stand-in)', 'Zepto (sandbox stand-in)']
    assert all(p['application_fee_amount'] > 0 and p['transfer_data']['destination'].startswith('acct_') for p in intents)
    assert sorted(p['amount'] for p in intents) == sorted([88, 1058, paise_to_cents(deal_amount, Decimal('85'))])
    assert len(view['receipts']) == 3 and all(r['status'] == 'succeeded' for r in view['receipts'])
    assert all(r['dashboard_url'].startswith('https://dashboard.stripe.com/test/payments/pi_') for r in view['receipts'])
    assert {r['kind'] for r in view['receipts']} == {'store', 'scout_seller'}
    assert view['approval']['status'] == 'used'
    refused(client.post(f'/api/tasks/{tid}/execute'), 409, 'invalid_state')  # one approval, one charge each
    assert len(w.fake.calls_for('payment_intents')) == 3
    # No real store order: no order or checkout tool reached any store.
    assert not ORDER_TOOLS & set(w.zdouble.names()) and not CHECKOUT_TOOLS & set(w.shop.calls)
    # Scout's lines in the store the user did not choose are cleared (and the cleared map persisted).
    assert w.instamart.cart == {} and w.instamart.managed[BUYER] == set()
    # Accepted items became taste signals (A4).
    with w.db.tx() as c:
        assert c.one("SELECT count(*) n FROM events WHERE aggregate_id=? AND kind='taste.signal'", (BUYER,))['n'] == 3

    # Delivery confirm records deal_closed.
    view = ok(client.post(f'/api/tasks/{tid}/lines/{cake}/confirm'))
    assert view['groups'][0]['lines'][0]['status'] == 'released'
    assert meter_counts(w.fake) == {'consumer_search': 5,       # 2 quick lines x 2 stores + 1 Shopify line
                                    'business_reach': 1,        # one verified seller asked to quote
                                    'consumer_negotiation': 1,  # one negotiation round
                                    'deal_closed': 1}
    idem = [o['idempotency_key'] if o else None for *_, o in w.fake.calls_for('meter_events')]
    ids = [p['identifier'] for _, _, p, _ in w.fake.calls_for('meter_events')]
    deal_id = neg['deal_id']
    assert len(set(ids)) == len(ids) and all(
        re.fullmatch(rf'{tid}:{tid}:L\d:[a-z_]+:\d+', i) or i == f'deal:{deal_id}:closed' for i in ids), (ids, idem)

    # Timeline has Stripe links.
    timeline = ok(client.get(f'/api/tasks/{tid}/timeline'))
    links = [l['url'] for ev in timeline['events'] for l in ev['links']]
    assert len([u for u in links if u.startswith('https://dashboard.stripe.com/test/payments/pi_')]) >= 3

    # The model never saw budgets, caps, floors, card data or credit balances.
    for name, data in w.llm.calls:
        assert not [k for k in keys(data) if PRIVATE_KEY.search(k)], (name, data)
        flat = str(data)
        for secret in ('600000', '300000', '1200000', CUSTOMER, 'pm_card'):
            assert secret not in flat, (name, secret)


def test_double_confirm_bills_deal_closed_once(world):
    w = world
    give_credits(w.db)
    client = w.client
    tid = ok(client.post('/api/tasks', json={'text': REQUEST}), 201)['task_id']
    view = ok(client.get(f'/api/tasks/{tid}'))
    cake = next(l['line_id'] for l in view['lines'] if l['tier'] == 'local')
    ok(client.post(f'/api/tasks/{tid}/cart/fill', json={}))
    ok(client.post(f'/api/tasks/{tid}/lines/{cake}/source'))
    w.now[0] += timedelta(seconds=1)
    ok(client.post(f'/api/tasks/{tid}/lines/{cake}/negotiate'))
    deal_id = ok(client.post(f'/api/tasks/{tid}/lines/{cake}/accept'))['deal_id']
    ok(client.post(f'/api/tasks/{tid}/approval'))
    ok(client.post(f'/api/tasks/{tid}/approval/approve'))
    ok(client.post(f'/api/tasks/{tid}/execute'))
    first = ok(client.post(f'/api/tasks/{tid}/lines/{cake}/confirm'))
    second = ok(client.post(f'/api/tasks/{tid}/lines/{cake}/confirm'))  # a double click: no error, no second bill
    assert second['groups'][0]['lines'][0]['status'] == first['groups'][0]['lines'][0]['status'] == 'released'
    assert meter_counts(w.fake)['deal_closed'] == 1
    with w.db.tx() as c:
        n = c.one("SELECT count(*) n FROM events WHERE aggregate_id=? AND kind='task.metered' "
                  "AND payload->>'event'='deal_closed' AND payload->>'deal_id'=?", (tid, deal_id))['n']
    assert n == 1


def test_user_lines_untouched_and_managed_lines_survive_restart(world):
    w = world
    give_credits(w.db)
    asyncio.run(w.zcart.add('alice', 'pv-balloons-xl', 'sp-balloons-xl', 2))  # the user's own Zepto line
    view = ok(w.client.post('/api/tasks', json={'text': REQUEST}), 201)
    tid = view['task_id']
    ok(w.client.post(f'/api/tasks/{tid}/cart/fill', json={'provider': 'zepto'}))
    assert zepto_cart(w) == {'pv-balloons-xl': 2, 'pv-candles': 1, 'pv-milk': 1}

    # Restart: fresh adapters with empty managed maps. The persisted map keeps Scout's lines Scout's.
    client = w.new_client()
    view = ok(client.post(f'/api/tasks/{tid}/approval'))
    comp = next(c for c in view['approval']['components'] if c['scope'] == 'store:zepto')
    assert comp['total_paise'] == 7500  # managed lines only, not the user's balloons
    ok(client.post(f'/api/tasks/{tid}/approval/approve'))
    asyncio.run(w.zcart.update('alice', [dict(product_variant_id='pv-balloons-xl', store_product_id='sp-balloons-xl',
                                              quantity=3)]))  # the user edits their own line after approving
    view = ok(w.new_client().post(f'/api/tasks/{tid}/execute'))
    (intent,) = [p for _, _, p, _ in w.fake.calls_for('payment_intents')]
    assert intent['amount'] == 88 and intent['metadata']['merchant'] == 'Zepto (sandbox stand-in)'
    assert zepto_cart(w) == {'pv-balloons-xl': 3, 'pv-candles': 1, 'pv-milk': 1}  # untouched by Scout
    with w.db.tx() as c:
        managed = c.all("SELECT payload FROM events WHERE aggregate_id=? AND kind='cart.managed'", (BUYER,))
    assert managed


def test_out_of_credits_refuses_before_provider_call(world):
    w = world  # no credits granted
    view = ok(w.client.post('/api/tasks', json={'text': REQUEST}), 201)
    tid = view['task_id']
    detail = refused(w.client.post(f'/api/tasks/{tid}/cart/fill', json={}), 402, 'out_of_credits')
    assert 'credit' in detail['message'].lower()
    assert 'search_products' not in w.zdouble.names() and w.instamart.searches == [] and w.shop.calls == []
    assert not w.fake.calls_for('meter_events')
    # Negotiation is gated the same way before any model call.
    calls = len(w.llm.calls)
    give_credits(w.db)
    cake = next(l['line_id'] for l in view['lines'] if l['tier'] == 'local')
    ok(w.client.post(f'/api/tasks/{tid}/lines/{cake}/source'))
    with w.db.tx() as c:  # spend every credit
        c.execute("INSERT INTO stripe_objects(kind,key,object_id,payload) VALUES('credit_usage','usage:drain','drain',"
                  "?::jsonb)", ('{"customer_id": "%s", "credits": 500, "event": "consumer_search"}' % CUSTOMER,))
    w.now[0] += timedelta(seconds=1)
    refused(w.client.post(f'/api/tasks/{tid}/lines/{cake}/negotiate'), 402, 'out_of_credits')
    assert not [n for n, _ in w.llm.calls[calls:] if n in ('BuyerDraft', 'SellerDraft')]
    assert 'consumer_negotiation' not in meter_counts(w.fake)


def test_pay_refused_when_guardrail_changed_after_approval(world):
    w = world
    give_credits(w.db)
    view = ok(w.client.post('/api/tasks', json={'text': REQUEST}), 201)
    tid = view['task_id']
    ok(w.client.post(f'/api/tasks/{tid}/cart/fill', json={'provider': 'zepto'}))
    ok(w.client.post(f'/api/tasks/{tid}/approval'))
    ok(w.client.post(f'/api/tasks/{tid}/approval/approve'))
    # The user lowers the per-order cap below the approved cart while the approval is live.
    OnboardingService(w.db).save_step(BUYER, 'guardrails', {**DEMO_ANSWERS['guardrails'], 'per_order_cap_paise': 5000})
    detail = refused(w.client.post(f'/api/tasks/{tid}/execute'), 409, 'payment_refused')
    assert '5000' not in detail['message'] and '7500' not in detail['message']
    assert w.fake.calls_for('payment_intents') == []
    with w.db.tx() as c:
        assert c.one('SELECT count(*) n FROM agent_payments')['n'] == 0
        rows = c.all("SELECT payload FROM events WHERE aggregate_id=? AND kind='task.payment_refused'", (tid,))
    from marketplace.db import loads
    (payload,) = [loads(r['payload']) for r in rows]
    assert payload == {'scope': 'store:zepto', 'reasons': ['over_order_cap']}  # reason codes only


def test_execute_needs_wallet_balance_then_pays_after_top_up(world):
    from marketplace.payments.topup import credit_topup
    w = world
    w.service().wallet.enforce_balance = True  # the app default; the fixture disables it for legacy flows
    give_credits(w.db)
    tid = ok(w.client.post('/api/tasks', json={'text': REQUEST}), 201)['task_id']
    ok(w.client.post(f'/api/tasks/{tid}/cart/fill', json={'provider': 'zepto'}))
    ok(w.client.post(f'/api/tasks/{tid}/approval'))
    ok(w.client.post(f'/api/tasks/{tid}/approval/approve'))
    detail = refused(w.client.post(f'/api/tasks/{tid}/execute'), 402, 'insufficient_wallet_balance')
    assert '7500' not in detail['message'] and 'wallet' in detail['message'].lower()
    assert w.fake.calls_for('payment_intents') == []
    with w.db.tx() as c:
        assert c.one('SELECT count(*) n FROM agent_payments')['n'] == 0
        assert c.one("SELECT count(*) n FROM events WHERE kind IN ('approval.consumed','approval.expired') "
                     "AND aggregate_id IN (SELECT aggregate_id FROM events WHERE kind='approval.granted')")['n'] == 0
        credit_topup(c, session_id='cs_task_topup', buyer_id=BUYER, amount_paise=7500)
    ok(w.client.post(f'/api/tasks/{tid}/execute'))  # the same approval still works after the top-up
    assert len(w.fake.calls_for('payment_intents')) == 1


def test_dispute_refunds_the_seller_charge(world):
    w = world
    give_credits(w.db)
    view = ok(w.client.post('/api/tasks', json={'text': REQUEST}), 201)
    tid = view['task_id']
    cake = next(l['line_id'] for l in view['lines'] if l['tier'] == 'local')
    ok(w.client.post(f'/api/tasks/{tid}/lines/{cake}/source'))
    ok(w.client.post(f'/api/tasks/{tid}/lines/{cake}/accept'))
    ok(w.client.post(f'/api/tasks/{tid}/approval'))
    ok(w.client.post(f'/api/tasks/{tid}/approval/approve'))
    ok(w.client.post(f'/api/tasks/{tid}/execute'))
    assert len(w.fake.calls_for('payment_intents')) == 1
    view = ok(w.client.post(f'/api/tasks/{tid}/lines/{cake}/dispute'))
    (_, _, params, options), = w.fake.calls_for('refunds')
    assert params['reverse_transfer'] is True and options['idempotency_key'].startswith('refund:deal:')
    assert [r['status'] for r in view['receipts']] == ['refunded']
    assert 'deal_closed' not in meter_counts(w.fake)


def test_billing_routes_use_the_signed_in_user_and_profile_is_public():
    from marketplace.billing_api import agent_profile_router, billing_router
    with isolated_database() as db:
        seed_demo_user(OnboardingService(db))
        fake = FakeStripe()
        app = FastAPI()
        app.include_router(billing_router(db, fake))
        app.include_router(agent_profile_router(env={}))
        client = TestClient(app)
        assert ok(client.get('/api/billing/credits')) == {'balance': 0, 'plan': 'free'}
        url = ok(client.post('/api/billing/credits/checkout', json={'pack': 'starter'}))['url']
        assert url.startswith('https://checkout.stripe.test/')
        (_, _, params, _), = fake.calls_for('sessions')
        with db.tx() as c:  # the customer was derived from (and saved on) the signed-in user
            cid = c.one('SELECT stripe_customer_id FROM buyer_agents WHERE buyer_id=?', (BUYER,))['stripe_customer_id']
        assert params['customer'] == cid
        refused(client.post('/api/billing/credits/checkout', json={'buyer_id': 'someone-else', 'pack': 'starter'}),
                422, 'invalid_request')
        profile = ok(client.get('/.well-known/ucp'))
        assert 'dev.ucp.shopping.cart' in profile['ucp']['capabilities'] and 'checkout' not in str(profile['ucp'])


def pi_keys(fake):
    return [o['idempotency_key'] for *_, o in fake.calls_for('payment_intents')]


def events_of(db, tid, kind):
    from marketplace.db import loads
    with db.tx() as c:
        return [loads(r['payload']) for r in c.all('SELECT payload FROM events WHERE aggregate_id=? AND kind=? '
                                                   'ORDER BY created_at', (tid, kind))]


def test_failure_after_create_does_not_double_charge(world):
    w = world
    give_credits(w.db)
    tid = ok(w.client.post('/api/tasks', json={'text': REQUEST}), 201)['task_id']
    ok(w.client.post(f'/api/tasks/{tid}/cart/fill', json={'provider': 'zepto'}))
    ok(w.client.post(f'/api/tasks/{tid}/approval'))
    ok(w.client.post(f'/api/tasks/{tid}/approval/approve'))
    # Stripe creates the PI, then the outcome is ambiguous (still processing when re-read).
    w.fake.intent_status = 'processing'
    refused(w.client.post(f'/api/tasks/{tid}/execute'), 409, 'payment_pending')
    (key,) = pi_keys(w.fake)
    assert key.startswith(f'pay:store:{tid}:zepto:')
    (pending,) = events_of(w.db, tid, 'task.payment_pending')
    assert pending['scope'] == 'store:zepto' and 'payment_intent_id' in pending
    # The money settles; the user approves again and Scout re-checks the SAME PI instead of charging again.
    w.fake.retrieve_status[pending['payment_intent_id']] = 'succeeded'
    ok(w.client.post(f'/api/tasks/{tid}/approval'))
    ok(w.client.post(f'/api/tasks/{tid}/approval/approve'))
    view = ok(w.client.post(f'/api/tasks/{tid}/execute'))
    assert pi_keys(w.fake) == [key]  # exactly one PaymentIntent create
    assert [(r['status'], r['payment_intent_id']) for r in view['receipts']] == [
        ('succeeded', pending['payment_intent_id'])]
    assert events_of(w.db, tid, 'task.store_order')


def test_store_step_failure_after_payment_refunds(world):
    w = world
    give_credits(w.db)
    tid = ok(w.client.post('/api/tasks', json={'text': REQUEST}), 201)['task_id']
    ok(w.client.post(f'/api/tasks/{tid}/cart/fill', json={'provider': 'instamart'}))
    ok(w.client.post(f'/api/tasks/{tid}/approval'))
    ok(w.client.post(f'/api/tasks/{tid}/approval/approve'))
    view = w.instamart.view

    async def broken(owner):  # any failure in the store step once money moved, not only a store error
        if w.fake.calls_for('payment_intents'):
            raise RuntimeError('store session crashed')
        return await view(owner)

    w.instamart.view = broken
    ok(w.client.post(f'/api/tasks/{tid}/execute'))
    assert len(w.fake.calls_for('payment_intents')) == 1
    (_, _, params, _), = w.fake.calls_for('refunds')
    (refund,) = events_of(w.db, tid, 'task.refunded')
    assert refund['scope'] == 'store:instamart' and refund['reason'] == 'store_failed'
    assert not events_of(w.db, tid, 'task.store_order')


class CapProbeLLM(FakeLLM):
    """The buyer model first bids below the private cap, then above it; the seller always asks above the cap."""

    def __init__(self):
        super().__init__()
        self.first_bid = None

    def complete(self, schema, system, data):
        if schema is BuyerDraft and not any(n == 'BuyerDraft' for n, _ in self.calls):
            self.calls.append((schema.__name__, data))
            return BuyerDraft(price=self.first_bid, message='Could you do a little better?')
        return super().complete(schema, system, data)


def test_cap_never_appears_in_thread(world):
    w = world
    give_credits(w.db)
    llm = CapProbeLLM()
    svc = w.service()
    svc.llm = llm
    for attr in ('seller_desk', 'sellers'):
        desk = getattr(svc.market, attr, None)
        if desk is not None and hasattr(desk, 'llm'):
            desk.llm = llm
    client = w.new_client(svc)
    view = ok(client.post('/api/tasks', json={'text': REQUEST}), 201)
    tid = view['task_id']
    cake = next(l['line_id'] for l in view['lines'] if l['tier'] == 'local')
    view = ok(client.post(f'/api/tasks/{tid}/lines/{cake}/source'))
    quote = view['groups'][0]['lines'][0]['quote_paise']
    cap = quote // 3 + 37  # far below the seller's floor: every seller ask stays above it
    llm.first_bid = cap - 5000
    OnboardingService(w.db).save_step(BUYER, 'guardrails', {**DEMO_ANSWERS['guardrails'], 'per_order_cap_paise': cap})
    w.now[0] += timedelta(seconds=1)
    neg = ok(client.post(f'/api/tasks/{tid}/lines/{cake}/negotiate'))
    w.now[0] += timedelta(seconds=1)
    neg = ok(client.post(f'/api/tasks/{tid}/lines/{cake}/negotiate'))
    buyer = [m for m in neg['messages'] if m['role'] == 'buyer']
    assert buyer[-1]['text'] == "That's more than I can do for this one." and buyer[-1]['offer_paise'] is None
    sellers = [m['offer_paise'] for m in neg['messages'] if m['role'] == 'seller' and m['offer_paise']]
    assert sellers and min(sellers) > cap
    forms = {str(cap), f'{cap / 100:.2f}', f'{cap // 100:,}', rupees(cap), f'{cap // 100}'}
    seller_inputs = [str(d) for n, d in llm.calls if n == 'SellerDraft']
    assert seller_inputs
    with w.db.tx() as c:  # every message of every thread, not only the one shown
        stored = [str(m) for m in c.all('SELECT role, text, offer FROM messages')]
    for text in [str(m) for m in neg['messages']] + stored + seller_inputs:
        assert not [f for f in forms if f in text], (text, forms)


def test_stripe_refusing_the_charge_is_a_clear_402_not_a_crash(world):
    import stripe
    w = world
    give_credits(w.db)
    tid = ok(w.client.post('/api/tasks', json={'text': REQUEST}), 201)['task_id']
    ok(w.client.post(f'/api/tasks/{tid}/cart/fill', json={'provider': 'zepto'}))
    ok(w.client.post(f'/api/tasks/{tid}/approval'))
    ok(w.client.post(f'/api/tasks/{tid}/approval/approve'))
    w.fake.create_error = stripe.InvalidRequestError('export transactions require a customer name and address', None)
    detail = refused(w.client.post(f'/api/tasks/{tid}/execute'), 402, 'payment_failed')
    assert 'export' not in detail['message'] and 'nothing was charged' in detail['message'].lower()

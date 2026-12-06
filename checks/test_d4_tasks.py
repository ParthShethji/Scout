"""Day 4 task API: the whole party flow over HTTP (/api/tasks), offline.

Temporary Supabase schema, mock ledger, fake ERC-8004 verifier, in-process fake Zepto store
(SCOUT_ZEPTO_FAKE=1), controlled clock. No chain, no live Zepto, no money.
"""
from datetime import datetime, timedelta, timezone

import pytest

pytest.importorskip('cryptography')

from fastapi import FastAPI
from fastapi.testclient import TestClient

from marketplace.db import isolated_database
from marketplace.onboarding import DEMO_BUYER_ID, OnboardingService, seed_demo_user
from marketplace.seed import seed
from marketplace.sellers import SELLERS
from marketplace.sellers.seed import seed_cake_shops
from marketplace.sellers.verification import fake_verifier
from marketplace.tasks_api import tasks_router
from marketplace.zepto_cart import ORDER_TOOLS
from marketplace.zepto_fake import FakeZeptoStore

START = datetime(2026, 12, 3, 6, 30, tzinfo=timezone.utc)
REQUEST = "Riya's birthday party on Saturday for 15 guests in Bengaluru, with decorations and snacks"
PRIVATE_WORDS = ('budget', 'cap', 'floor', 'limit', 'share')

# Key sets from frontend/src/workspace/types.ts (contract) plus the optional fields added on Day 4.
TASK_VIEW = {'task_id', 'buyer_id', 'title', 'request_text', 'created_at', 'stage', 'budget', 'settings', 'groups',
             'approval', 'receipts', 'next_actions'}
SUMMARY = {'task_id', 'title', 'stage', 'status_text', 'progress', 'updated_at'}
BUDGET = {'total_paise', 'committed_paise', 'remaining_paise', 'by_source'}
SETTINGS = {'approval_mode', 'payment_mode', 'real_available', 'real_unavailable_reason'}
SELLER = {'name', 'agent_id', 'verified', 'registration_url'}
LOCAL_LINE = {'line_id', 'title', 'detail', 'status', 'budget_share_paise', 'seller', 'quote_paise', 'agreed_paise',
              'usdc_units', 'deal_id', 'thread_id'}
PICK = {'phrase', 'title', 'product_variant_id', 'store_product_id', 'quantity', 'unit_price_paise', 'in_cart'}
MISS = {'phrase', 'reason'}
MISS_FOUND = MISS | {'product_variant_id', 'store_product_id', 'title', 'quantity', 'unit_price_paise'}
QUICK_LINE = {'line_id', 'title', 'optional', 'budget_share_paise', 'planned_paise', 'within_budget', 'picks',
              'misses', 'searched'}
CART_ITEM = {'product_variant_id', 'store_product_id', 'name', 'quantity', 'unit_price_paise'}
CART = {'provider', 'store_label', 'items', 'subtotal_paise', 'cart_hash', 'fees_note', 'compare', 'delivery_note'}
COMPONENT = {'scope', 'title', 'detail', 'total_paise', 'usdc_units'}
APPROVAL = {'request_id', 'status', 'mode', 'payment_mode', 'components', 'total_paise',
            'budget_remaining_after_paise', 'expires_at', 'escalated', 'escalation_reason'}
RECEIPT = {'provider', 'mode', 'order_placed', 'subtotal_paise', 'notice'}
SELLER_CHECKED = {'name', 'agent_id', 'status', 'reason', 'checks', 'verified', 'registration_url'}
OFFER = {'by', 'price_paise', 'at', 'agreed'}
MESSAGE = {'role', 'text', 'offer_paise', 'at', 'blocked', 'link'}
NEGOTIATION = {'task_id', 'line_id', 'title', 'detail', 'status', 'sellers', 'quote_fee_usdc_units',
               'first_quote_paise', 'agreed_paise', 'saved_paise', 'usdc_units', 'offers', 'messages',
               'can_negotiate', 'can_accept', 'deal_id'}
EVENT = {'event_id', 'at', 'kind', 'title', 'detail', 'tone', 'category', 'links'}
MONEY = {'in_escrow_paise', 'paid_out_paise', 'refunded_paise', 'quote_fees_usdc_units', 'line_id'}


def fake_quote_fetcher(clock):
    """Stands in for x402: quotes from the menu, plus a recorded (fake) 0.01 USDC payment."""
    def fetch(seller_id, request):
        return {'quote': SELLERS[seller_id].shop.quote(request, clock()),
                'payment': {'transaction_id': '0.0.1@1.2', 'usdc_units': 10000, 'network': 'hedera-testnet',
                            'hashscan': 'https://hashscan.io/testnet/transaction/0.0.1-1-2'}}
    return fetch


@pytest.fixture
def env():
    with isolated_database() as db:
        seed(db); seed_cake_shops(db)
        now = [START]
        clock = lambda: now[0]
        seed_demo_user(OnboardingService(db, clock=clock))

        def sleep(seconds):
            now[0] += timedelta(seconds=seconds)
        store = FakeZeptoStore()
        environ = {'SCOUT_ZEPTO_FAKE': '1', 'SCOUT_INR_PER_USDC': '85', 'SCOUT_USDC_DEMO_SCALE': '0.01'}
        app = FastAPI()
        app.include_router(tasks_router(db, clock=clock, env=environ, seller_verifier=fake_verifier({206}),
                                        quote_fetcher=fake_quote_fetcher(clock), sleep=sleep, fake_store=store,
                                        planner_client=None))
        yield dict(db=db, now=now, client=TestClient(app), store=store, environ=environ)


def ok(response, status=200):
    assert response.status_code == status, response.text
    return response.json()


def refused(response, status, code):
    assert response.status_code == status, response.text
    detail = response.json()['detail']
    assert set(detail) == {'code', 'message'} and detail['code'] == code
    return detail


def check_task_shape(view):
    assert set(view) == TASK_VIEW
    assert set(view['budget']) == BUDGET and set(view['budget']['by_source']) == {'local', 'quick_commerce', 'ecommerce'}
    assert set(view['settings']) == SETTINGS
    local, quick, ecommerce = view['groups']
    assert set(local) == {'source', 'lines'} and local['source'] == 'local'
    for line in local['lines']:
        assert set(line) == LOCAL_LINE
        assert line['seller'] is None or set(line['seller']) == SELLER
    assert set(quick) == {'source', 'provider', 'lines', 'cart'} and quick['provider'] == 'zepto'
    for line in quick['lines']:
        assert set(line) == QUICK_LINE
        assert all(set(p) == PICK for p in line['picks'])
        assert all(set(m) in (MISS, MISS_FOUND) for m in line['misses'])
    if quick['cart'] is not None:
        assert set(quick['cart']) == CART and all(set(i) == CART_ITEM for i in quick['cart']['items'])
    assert ecommerce == {'source': 'ecommerce', 'lines': [], 'available': False}
    if view['approval'] is not None:
        assert set(view['approval']) == APPROVAL
        assert all(set(c) == COMPONENT for c in view['approval']['components'])
    assert all(set(r) == RECEIPT for r in view['receipts'])


def kinds(db, prefix):
    with db.tx() as c:
        return [r['kind'] for r in c.all('SELECT kind FROM events WHERE kind LIKE ?', (prefix + '%',))]


def deal_state(db, deal_id):
    with db.tx() as c:
        return c.one('SELECT state FROM deals WHERE deal_id=?', (deal_id,))['state']


def create(client):
    view = ok(client.post('/api/tasks', json={'buyer_id': DEMO_BUYER_ID, 'text': REQUEST}), 201)
    check_task_shape(view)
    return view


def agree_cake(e, task):
    client, tid = e['client'], task['task_id']
    cake = task['groups'][0]['lines'][0]
    view = ok(client.post(f'/api/tasks/{tid}/lines/{cake["line_id"]}/source'))
    check_task_shape(view)
    line = view['groups'][0]['lines'][0]
    assert line['status'] == 'negotiating' and line['quote_paise'] == 240000
    assert line['seller']['name'] == 'Crumbs & Co.' and line['seller']['verified'] is True
    for _ in range(3):
        e['now'][0] += timedelta(seconds=1)
        neg = ok(client.post(f'/api/tasks/{tid}/lines/{cake["line_id"]}/negotiate'))
    assert neg['can_accept'] and neg['offers'][-1]['price_paise'] == 205000
    neg = ok(client.post(f'/api/tasks/{tid}/lines/{cake["line_id"]}/accept'))
    assert neg['status'] == 'agreed' and neg['deal_id']
    return cake['line_id'], neg


def test_whole_flow_over_http(env):
    e = env
    client, db = e['client'], e['db']
    task = create(client)
    tid = task['task_id']
    assert task['title'] == "Riya's birthday party" and task['stage'] == 'plan'
    assert task['budget']['total_paise'] == 600000 and task['budget']['committed_paise'] == 0
    assert task['settings'] == {'approval_mode': 'approve_final', 'payment_mode': 'test', 'real_available': False,
                                'real_unavailable_reason': 'Real payments are not enabled on this server'}
    assert set(task['next_actions']) == {'source_local', 'fill_cart'}
    assert [t['task_id'] for t in ok(client.get('/api/tasks', params={'buyer_id': DEMO_BUYER_ID}))] == [tid]

    # Local line: discovery -> RFQ with paid quotes -> opened -> negotiate -> accept.
    cake_line, neg = agree_cake(e, task)
    assert set(neg) == NEGOTIATION
    assert all(set(s) == SELLER_CHECKED for s in neg['sellers'])
    assert all(set(o) == OFFER for o in neg['offers']) and all(set(m) == MESSAGE for m in neg['messages'])
    chosen, rejected = neg['sellers'][0], neg['sellers'][-1]
    assert chosen['name'] == 'Crumbs & Co.' and chosen['status'] == 'chosen' and chosen['agent_id'] == '206'
    assert rejected['name'] == 'Sugar Rush Bakery' and rejected['status'] == 'rejected'
    assert rejected['reason'] == 'Not a registered agent' and rejected['verified'] is False
    assert neg['first_quote_paise'] == 240000 and neg['agreed_paise'] == 205000 and neg['saved_paise'] == 35000
    assert neg['quote_fee_usdc_units'] == 10000 and neg['usdc_units'] == 241176  # 2050 / 85 * 0.01
    assert neg['offers'][0] == {'by': 'seller', 'price_paise': 240000, 'at': neg['offers'][0]['at'], 'agreed': False}
    assert neg['offers'][-1]['agreed'] is True and not neg['can_negotiate']
    assert ok(client.get(f'/api/tasks/{tid}/lines/{cake_line}/negotiation')) == neg

    # Quick commerce: fake Zepto store, one planner line stays one line with its fair share.
    view = ok(client.post(f'/api/tasks/{tid}/cart/fill', json={'provider': 'zepto'}))
    check_task_shape(view)
    quick = view['groups'][1]
    decor = next(l for l in quick['lines'] if l['line_id'].endswith('-decorations'))
    assert [p['phrase'] for p in decor['picks']] == ['balloons', 'happy birthday banner', 'birthday candles', 'party poppers']
    assert decor['misses'] == [] and decor['within_budget'] and decor['planned_paise'] == 2 * 9900 + 19900 + 4500 + 3 * 24900
    assert all(l['searched'] for l in quick['lines'])
    cart = quick['cart']
    assert cart['store_label'] == 'Demo store' and cart['subtotal_paise'] > 0
    assert cart['delivery_note'] == 'Delivered before 6 pm Saturday · Bengaluru'
    assert view['budget']['by_source'] == {'local': 205000, 'quick_commerce': cart['subtotal_paise'], 'ecommerce': 0}
    assert view['next_actions'] == ['request_approval'] and view['stage'] == 'approve'

    # Nothing moves before an approval exists.
    refused(client.post(f'/api/tasks/{tid}/execute'), 409, 'approval_required')
    assert deal_state(db, neg['deal_id']) == 'AGREED' and kinds(db, 'zepto.receipt') == []
    assert kinds(db, 'settlement.') == []

    view = ok(client.post(f'/api/tasks/{tid}/approval'))
    check_task_shape(view)
    approval = view['approval']
    assert approval['status'] == 'pending' and view['next_actions'] == ['approve']
    assert [c['scope'] for c in approval['components']] == ['cake_deal', 'zepto_cart']
    assert approval['components'][0]['title'] == 'Cake from Crumbs & Co.' and approval['components'][0]['usdc_units'] == 241176
    assert approval['total_paise'] == 205000 + cart['subtotal_paise']
    assert approval['budget_remaining_after_paise'] == 600000 - approval['total_paise']
    refused(client.post(f'/api/tasks/{tid}/execute'), 409, 'approval_required')  # pending is not approved
    assert deal_state(db, neg['deal_id']) == 'AGREED' and kinds(db, 'zepto.receipt') == []

    view = ok(client.post(f'/api/tasks/{tid}/approval/approve'))
    assert view['approval']['status'] == 'approved' and view['stage'] == 'pay' and view['next_actions'] == ['execute']

    view = ok(client.post(f'/api/tasks/{tid}/execute'))
    check_task_shape(view)
    assert deal_state(db, neg['deal_id']) == 'HELD'
    assert view['groups'][0]['lines'][0]['status'] == 'held'
    assert view['receipts'] == [{'provider': 'zepto', 'mode': 'test', 'order_placed': False,
                                 'subtotal_paise': cart['subtotal_paise'], 'notice': view['receipts'][0]['notice']}]
    assert view['approval']['status'] == 'used' and view['stage'] == 'deliver'
    assert set(view['next_actions']) == {'confirm_delivery', 'dispute'}
    assert kinds(db, 'approval.consumed') == ['approval.consumed'] * 2
    assert not ORDER_TOOLS & set(e['store'].double(DEMO_BUYER_ID).names())
    refused(client.post(f'/api/tasks/{tid}/execute'), 409, 'invalid_state')  # nothing left to pay for

    timeline = ok(client.get(f'/api/tasks/{tid}/timeline'))
    assert timeline['money'] == {'in_escrow_paise': 205000, 'paid_out_paise': 0, 'refunded_paise': 0,
                                 'quote_fees_usdc_units': 10000, 'line_id': cake_line}

    view = ok(client.post(f'/api/tasks/{tid}/lines/{cake_line}/confirm'))
    assert view['groups'][0]['lines'][0]['status'] == 'released' and view['stage'] == 'done'
    assert view['next_actions'] == []

    timeline = ok(client.get(f'/api/tasks/{tid}/timeline'))
    assert set(timeline) == {'task_id', 'events', 'money', 'topic'} and set(timeline['money']) == MONEY
    assert all(set(ev) == EVENT for ev in timeline['events'])
    order = [ev['kind'] for ev in timeline['events']]
    for step in ('plan.created', 'identity.verified', 'identity.rejected', 'quote.paid', 'rfq.unsealed',
                 'negotiation.turn', 'deal.agreed', 'task.cart_filled', 'approval.requested', 'approval.approved',
                 'settlement.hold', 'zepto.receipt', 'deal.confirmed', 'settlement.release'):
        assert step in order, step
    assert order.index('plan.created') < order.index('deal.agreed') < order.index('approval.approved') \
        < order.index('settlement.hold') < order.index('settlement.release')
    assert [ev['at'] for ev in timeline['events']] == sorted((ev['at'] for ev in timeline['events']),
                                                             key=datetime.fromisoformat)
    hold = next(ev for ev in timeline['events'] if ev['kind'] == 'settlement.hold')
    assert hold['tone'] == 'held' and hold['category'] == 'money' and hold['title'] == '₹2,050 held in escrow'
    rejected_ev = next(ev for ev in timeline['events'] if ev['kind'] == 'identity.rejected')
    assert rejected_ev['tone'] == 'refused' and 'Sugar Rush' in rejected_ev['title']
    assert timeline['money']['paid_out_paise'] == 205000 and timeline['money']['in_escrow_paise'] == 0
    assert timeline['topic'] is None or timeline['topic']['url'].endswith(timeline['topic']['id'])

    summary = ok(client.get('/api/tasks', params={'buyer_id': DEMO_BUYER_ID}))[0]
    assert set(summary) == SUMMARY and summary['stage'] == 'done' and summary['progress'] == 1

    # Privacy: task events carry no budgets, shares or caps; nothing private in the public plan.
    with db.tx() as c:
        rows = c.all("SELECT kind,payload FROM events WHERE kind LIKE ? OR kind LIKE ? OR kind LIKE ?",
                     ('task.%', 'identity.%', 'zepto.%'))
    for row in rows:
        text = str(row['payload']).lower()
        assert not any(w in text for w in PRIVATE_WORDS), row['kind']


def test_changed_cart_after_approval_is_refused_and_nothing_moves(env):
    e = env
    client, db = e['client'], e['db']
    task = create(client)
    tid = task['task_id']
    _, neg = agree_cake(e, task)
    view = ok(client.post(f'/api/tasks/{tid}/cart/fill', json={}))
    ok(client.post(f'/api/tasks/{tid}/approval'))
    ok(client.post(f'/api/tasks/{tid}/approval/approve'))
    item = view['groups'][1]['cart']['items'][0]
    view = ok(client.post(f'/api/tasks/{tid}/cart/items', json={
        'product_variant_id': item['product_variant_id'], 'store_product_id': item['store_product_id'],
        'quantity': item['quantity'] + 1}))
    assert view['groups'][1]['cart']['items'][0]['quantity'] == item['quantity'] + 1
    refused(client.post(f'/api/tasks/{tid}/execute'), 409, 'approval_mismatch')
    assert deal_state(db, neg['deal_id']) == 'AGREED'
    assert kinds(db, 'settlement.') == [] and kinds(db, 'zepto.receipt') == [] and kinds(db, 'approval.consumed') == []
    assert 'request_approval' in ok(client.get(f'/api/tasks/{tid}'))['next_actions']
    # A fresh approval over the changed cart works (a later instant, so it orders after the old grants).
    e['now'][0] += timedelta(seconds=5)
    ok(client.post(f'/api/tasks/{tid}/approval'))
    ok(client.post(f'/api/tasks/{tid}/approval/approve'))
    assert ok(client.post(f'/api/tasks/{tid}/execute'))['receipts'][0]['order_placed'] is False


def test_real_payment_mode_is_refused(env):
    e = env
    client = e['client']
    tid = create(client)['task_id']
    refused(client.patch(f'/api/tasks/{tid}/settings', json={'payment_mode': 'real'}), 409, 'real_mode_not_enabled')
    e['environ']['CI'] = 'true'
    e['environ']['SCOUT_ZEPTO_REAL_ORDERS'] = 'i-approve-real-rupee-orders'
    refused(client.patch(f'/api/tasks/{tid}/settings', json={'payment_mode': 'real'}), 409, 'real_mode_forbidden_in_ci')
    view = ok(client.get(f'/api/tasks/{tid}'))
    assert view['settings']['payment_mode'] == 'test' and view['settings']['real_available'] is False
    assert view['settings']['real_unavailable_reason'] == 'Real payments are disabled in CI and tests'
    del e['environ']['CI']
    refused(client.patch(f'/api/tasks/{tid}/settings', json={'payment_mode': 'real'}), 409,
            'real_mode_payment_method_not_chosen')
    view = ok(client.patch(f'/api/tasks/{tid}/settings', json={'approval_mode': 'approve_each'}))
    assert view['settings']['approval_mode'] == 'approve_each' and view['settings']['payment_mode'] == 'test'


def test_errors_never_echo_bodies_and_skip_updates_the_cart(env):
    client = env['client']
    secret = 'budget 98765 upi me@okbank'
    detail = refused(client.post('/api/tasks', json={'buyer_id': DEMO_BUYER_ID, 'text': 'x', 'extra': secret}),
                     422, 'invalid_request')
    assert '98765' not in str(detail) and 'okbank' not in str(detail)
    refused(client.patch('/api/tasks/party-missing/settings', json={'approval_mode': secret}), 422, 'invalid_request')
    refused(client.get('/api/tasks/party-missing'), 404, 'not_found')
    refused(client.post('/api/tasks', json={'buyer_id': 'nobody', 'text': REQUEST}), 404, 'not_found')

    task = create(client)
    tid = task['task_id']
    decor = next(l for l in task['groups'][1]['lines'] if l['line_id'].endswith('-decorations'))
    refused(client.post(f'/api/tasks/{tid}/approval'), 409, 'invalid_state')
    refused(client.post(f'/api/tasks/{tid}/cart/lines/{decor["line_id"]}/skip', json={'phrase': 'unicorns'}), 404,
            'not_found')
    before = ok(client.post(f'/api/tasks/{tid}/cart/fill', json={}))['groups'][1]['cart']['subtotal_paise']
    view = ok(client.post(f'/api/tasks/{tid}/cart/lines/{decor["line_id"]}/skip', json={'phrase': 'party poppers'}))
    line = next(l for l in view['groups'][1]['lines'] if l['line_id'] == decor['line_id'])
    assert 'party poppers' not in [p['phrase'] for p in line['picks']]
    assert {'phrase': 'party poppers', 'reason': 'skipped'} in line['misses']
    assert view['groups'][1]['cart']['subtotal_paise'] == before - 3 * 24900
    refused(client.post(f'/api/tasks/{tid}/cart/items', json={'product_variant_id': 'pv-x', 'store_product_id': 'sp-x',
                                                               'quantity': 99}), 422, 'invalid_request')


def test_mounted_in_create_app(monkeypatch):
    from marketplace.api import create_app
    monkeypatch.setenv('SCOUT_ZEPTO_FAKE', '1')
    with isolated_database() as db:
        seed(db); seed_cake_shops(db)
        seed_demo_user(OnboardingService(db))
        client = TestClient(create_app(db=db))
        view = ok(client.post('/api/tasks', json={'buyer_id': DEMO_BUYER_ID,
                                                  'text': 'Birthday party next Saturday for 12 guests in Bengaluru'}), 201)
        check_task_shape(view)
        view = ok(client.post(f"/api/tasks/{view['task_id']}/cart/fill", json={}))
        assert view['groups'][1]['cart']['store_label'] == 'Demo store'
        assert ok(client.get(f"/api/tasks/{view['task_id']}/timeline"))['task_id'] == view['task_id']


def test_without_fake_store_a_buyer_needs_a_linked_zepto_account(env):
    e = env
    del e['environ']['SCOUT_ZEPTO_FAKE']
    client = e['client']
    tid = create(client)['task_id']
    refused(client.post(f'/api/tasks/{tid}/cart/fill', json={}), 409, 'zepto_not_connected')

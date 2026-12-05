"""Day 5 edge cases over the task API (/api/tasks), offline.

Temporary Supabase schema (isolated_database, one session connection with normal BEGIN..COMMIT per
transaction), mock ledger, mutable fake ERC-8004 verifier, in-process fake Zepto store, controlled
clock. Real Zepto ordering and payment tools are never reachable: the store is the double and the
payment mode is test. Live evidence for the on-chain halves of these cases is cited in
docs/day5-safety.md (Day 1 replay reverts, Day 4 revoked allowance / reclaim after expiry).
"""
from datetime import datetime, timedelta, timezone

import pytest

pytest.importorskip('cryptography')

from fastapi import FastAPI
from fastapi.testclient import TestClient

from marketplace.approvals import ApprovalConsumed, ApprovalService
from marketplace.db import dumps, isolated_database, loads
from marketplace.onboarding import DEMO_BUYER_ID, OnboardingService, seed_demo_user
from marketplace.seed import seed
from marketplace.sellers import SELLERS
from marketplace.sellers.seed import seed_cake_shops
from marketplace.sellers.verification import Verification
from marketplace.service import Marketplace, deal_content_hash
from marketplace.settlement import MockLedger
from marketplace.simulation import session_database
from marketplace.tasks import TaskService
from marketplace.tasks_api import tasks_router
from marketplace.zepto_cart import ORDER_TOOLS
from marketplace.zepto_fake import FakeZeptoStore

START = datetime(2026, 12, 3, 6, 30, tzinfo=timezone.utc)
REQUEST = "Riya's birthday party on Saturday for 15 guests in Bengaluru, with decorations and snacks"
ENV = {'SCOUT_ZEPTO_FAKE': '1', 'SCOUT_INR_PER_USDC': '85', 'SCOUT_USDC_DEMO_SCALE': '0.01'}


class Identity:
    """Mutable verifier: Crumbs (206) verifies until the test says otherwise."""

    def __init__(self):
        self.reasons = []

    def __call__(self, record):
        if record.agent_id == 206 and not self.reasons:
            return Verification(record.seller_id, 206, 'verified', True, 'fake')
        return Verification(record.seller_id, record.agent_id or record.claimed_agent_id, 'rejected', False, 'fake',
                            list(self.reasons) or ['agent is not registered in the ERC-8004 Identity Registry'])


class Ledger(MockLedger):
    """MockLedger whose hold can be made to revert, like authorize after the allowance was revoked."""
    revoked = False

    def hold(self, c, deal, now):
        if self.revoked:
            raise ValueError('Escrow authorize reverted: AMOUNT_EXCEEDS_ALLOWANCE')
        return super().hold(c, deal, now)


@pytest.fixture
def env():
    with isolated_database() as base:
        db = session_database(base.schema, lazy=False)
        try:
            seed(db); seed_cake_shops(db)
            now = [START]
            clock = lambda: now[0]
            seed_demo_user(OnboardingService(db, clock=clock))
            identity, ledger, store = Identity(), Ledger(), FakeZeptoStore()
            approvals = ApprovalService(db, env=ENV)

            def quotes(seller_id, request):
                return {'quote': SELLERS[seller_id].shop.quote(request, clock()),
                        'payment': {'transaction_id': '0.0.1@1.2', 'usdc_units': 10000}}
            market = Marketplace(db, clock=clock, approvals=approvals, seller_verifier=identity, quote_fetcher=quotes,
                                 settlement=ledger, reputation=lambda *a: None)

            def sleep(seconds):
                now[0] += timedelta(seconds=seconds)
            service = TaskService(db, clock=clock, env=dict(ENV), market=market, approvals=approvals,
                                  planner_client=None, sleep=sleep, fake_store=store)
            app = FastAPI()
            app.include_router(tasks_router(db, service=service))
            yield dict(db=db, now=now, client=TestClient(app), store=store, identity=identity, ledger=ledger,
                       market=market, approvals=approvals, double=store.double(DEMO_BUYER_ID))
        finally:
            db.close()


def ok(response, status=200):
    assert response.status_code == status, response.text
    return response.json()


def refused(response, status, code):
    assert response.status_code == status, response.text
    detail = response.json()['detail']
    assert detail['code'] == code, detail
    return detail


def one(db, sql, *params):
    with db.tx() as c:
        return c.one(sql, params)


def money(db):
    with db.tx() as c:
        return {'holds': c.one("SELECT count(*) n FROM settlement_operations WHERE operation='hold'")['n'],
                'receipts': c.one("SELECT count(*) n FROM events WHERE kind='zepto.receipt'")['n']}


def flip_eggless(db, value):
    with db.tx() as c:
        row = c.one("SELECT attributes FROM listings WHERE listing_id='crumbs-chocolate'")
        c.execute("UPDATE listings SET attributes=? WHERE listing_id='crumbs-chocolate'",
                  (dumps({**loads(row['attributes']), 'eggless': value}),))


def sourced(e):
    client = e['client']
    task = ok(client.post('/api/tasks', json={'buyer_id': DEMO_BUYER_ID, 'text': REQUEST}), 201)
    tid, line = task['task_id'], task['groups'][0]['lines'][0]['line_id']
    view = ok(client.post(f'/api/tasks/{tid}/lines/{line}/source'))
    assert view['groups'][0]['lines'][0]['status'] == 'negotiating'
    for _ in range(3):
        e['now'][0] += timedelta(seconds=1)
        ok(client.post(f'/api/tasks/{tid}/lines/{line}/negotiate'))
    return tid, line


def approved(e, fill=True):
    """Task with an agreed cake (₹2,050 from Crumbs), a filled demo cart and one approval for both."""
    client = e['client']
    tid, line = sourced(e)
    neg = ok(client.post(f'/api/tasks/{tid}/lines/{line}/accept'))
    assert neg['status'] == 'agreed'
    if fill:
        ok(client.post(f'/api/tasks/{tid}/cart/fill', json={}))
    ok(client.post(f'/api/tasks/{tid}/approval'))
    view = ok(client.post(f'/api/tasks/{tid}/approval/approve'))
    assert view['approval']['status'] == 'approved' and 'execute' in view['next_actions']
    return tid, line, neg['deal_id']


def timeline_kinds(client, tid):
    return {ev['kind']: ev for ev in ok(client.get(f'/api/tasks/{tid}/timeline'))['events']}


# ----- onboarding preference conflict: eggless profile, non-eggless offer ---------------------------------
def test_non_eggless_offer_is_refused_at_accept_with_a_visible_reason(env):
    e = env
    client, db = e['client'], e['db']
    tid, line = sourced(e)
    flip_eggless(db, 'false')  # the shop changes its listing after quoting
    detail = refused(client.post(f'/api/tasks/{tid}/lines/{line}/accept'), 409, 'invalid_state')
    assert detail['message'] == 'Offer refused: not eggless'
    assert one(db, 'SELECT count(*) n FROM deals')['n'] == 0 and money(db) == {'holds': 0, 'receipts': 0}
    neg = ok(client.get(f'/api/tasks/{tid}/lines/{line}/negotiation'))
    crumbs = next(s for s in neg['sellers'] if s['name'] == 'Crumbs & Co.')
    assert crumbs['status'] == 'rejected' and crumbs['reason'] == 'not eggless'
    assert any(m['role'] == 'system' and m['text'].startswith('Offer refused: not eggless') for m in neg['messages'])
    assert neg['status'] == 'planned' and not neg['can_accept']  # the line can be sourced again
    ev = timeline_kinds(client, tid)['offer.refused']
    assert ev['tone'] == 'refused' and ev['title'] == 'Crumbs & Co. offer refused' and ev['detail'].startswith('not eggless')
    # Sourcing again screens the non-eggless listing out before any quote is bought.
    flip_eggless(db, 'false')
    refused(client.post(f'/api/tasks/{tid}/lines/{line}/source'), 409, 'no_sellers')


def test_listing_turning_non_eggless_after_approval_stops_the_whole_payment(env):
    e = env
    client, db = e['client'], e['db']
    tid, line, deal_id = approved(e)
    flip_eggless(db, 'false')
    detail = refused(client.post(f'/api/tasks/{tid}/execute'), 409, 'invalid_state')
    assert detail['message'] == 'Hold refused: not eggless. Nothing was paid.'
    assert money(db) == {'holds': 0, 'receipts': 0}  # the Zepto part did not run either
    assert one(db, 'SELECT state FROM deals WHERE deal_id=?', deal_id)['state'] == 'TIMEOUT'
    assert one(db, "SELECT count(*) n FROM events WHERE kind='approval.consumed'")['n'] == 0
    view = ok(client.get(f'/api/tasks/{tid}'))
    assert view['groups'][0]['lines'][0]['status'] == 'planned' and 'source_local' in view['next_actions']
    events = timeline_kinds(client, tid)
    assert events['deal.refused']['title'] == 'Payment stopped' and 'not eggless' in events['deal.refused']['detail']
    neg = ok(client.get(f'/api/tasks/{tid}/lines/{line}/negotiation'))
    assert any(m['role'] == 'system' and 'Payment stopped: not eggless' in m['text'] for m in neg['messages'])
    assert neg['agreed_paise'] is None and all(not o['agreed'] for o in neg['offers'])
    # The cart approval belonged to the same request: the buyer is asked again, then only the cart runs.
    refused(client.post(f'/api/tasks/{tid}/execute'), 409, 'approval_mismatch')
    ok(client.post(f'/api/tasks/{tid}/approval'))
    ok(client.post(f'/api/tasks/{tid}/approval/approve'))
    assert ok(client.post(f'/api/tasks/{tid}/execute'))['receipts'][0]['order_placed'] is False
    assert money(db) == {'holds': 0, 'receipts': 1}


# ----- seller identity ----------------------------------------------------------------------------------
@pytest.mark.parametrize('reasons', [['agent is not registered in the ERC-8004 Identity Registry'],
                                     ['payout address does not match the expected escrow recipient']])
def test_seller_identity_or_payout_changed_after_agreement_gets_no_hold(env, reasons):
    e = env
    client, db = e['client'], e['db']
    tid, line, deal_id = approved(e, fill=False)
    e['identity'].reasons = reasons
    detail = refused(client.post(f'/api/tasks/{tid}/execute'), 409, 'invalid_state')
    assert detail['message'] == f'Hold refused: seller failed ERC-8004 verification: {reasons[0]}. Nothing was paid.'
    assert money(db)['holds'] == 0
    assert one(db, 'SELECT state FROM deals WHERE deal_id=?', deal_id)['state'] == 'TIMEOUT'
    assert timeline_kinds(client, tid)['deal.refused']['detail'].startswith('seller failed ERC-8004 verification')
    # Sourcing again: the seller is now screened out before quoting (no paid quote, no thread).
    refused(client.post(f'/api/tasks/{tid}/lines/{line}/source'), 409, 'no_sellers')


def test_unregistered_seller_is_never_quoted_or_paid(env):
    e = env
    client, db = e['client'], e['db']
    tid, line = sourced(e)
    neg = ok(client.get(f'/api/tasks/{tid}/lines/{line}/negotiation'))
    sugar = next(s for s in neg['sellers'] if s['name'] == 'Sugar Rush Bakery')
    assert sugar == {**sugar, 'status': 'rejected', 'reason': 'Not a registered agent', 'verified': False, 'agent_id': None}
    with db.tx() as c:
        assert c.one("SELECT count(*) n FROM threads WHERE listing_id LIKE ?", ('sugar-rush%',))['n'] == 0
        assert c.one("SELECT count(*) n FROM events WHERE kind='quote.paid' AND payload->>'listing_id' LIKE ?",
                     ('sugar-rush%',))['n'] == 0
    # Even pushed directly, the marketplace refuses to accept an unregistered seller's offer.
    with db.tx() as c:
        crumbs = c.one("SELECT thread_id FROM threads WHERE listing_id='crumbs-chocolate'")['thread_id']
    e['identity'].reasons = ['agent is not registered in the ERC-8004 Identity Registry']
    with pytest.raises(ValueError, match='Offer refused: seller failed ERC-8004 verification'):
        e['market'].accept(crumbs)
    assert one(db, 'SELECT count(*) n FROM deals')['n'] == 0


# ----- replayed payment, expired authorization, revoked allowance -------------------------------------------
def test_second_hold_for_the_same_deal_moves_nothing(env):
    e = env
    client, db, market = e['client'], e['db'], e['market']
    tid, _, deal_id = approved(e)
    ok(client.post(f'/api/tasks/{tid}/execute'))
    assert money(db) == {'holds': 1, 'receipts': 1}
    deal = market.deal(deal_id)
    # Same deal => same escrow salt / PaymentInfo: the service answers HELD, the ledger records nothing new.
    assert market.hold(deal_id, party_id=tid) == {'status': 'HELD'}
    with db.tx() as c:
        assert e['ledger'].hold(c, deal, START)['status'] == 'HELD'  # idempotent replay of the same operation
        assert c.one("SELECT count(*) n FROM events WHERE kind='settlement.hold'")['n'] == 1
    assert money(db) == {'holds': 1, 'receipts': 1}
    with pytest.raises(ApprovalConsumed):
        e['approvals'].require(party_id=tid, scope='cake_deal', content_hash=deal_content_hash(deal),
                               total_paise=int(deal['amount']), now=e['now'][0])
    refused(client.post(f'/api/tasks/{tid}/execute'), 409, 'invalid_state')
    assert money(db) == {'holds': 1, 'receipts': 1}


def test_expired_authorization_needs_a_new_approval(env):
    e = env
    client, db = e['client'], e['db']
    tid, _, _ = approved(e)
    e['now'][0] += timedelta(minutes=11)
    refused(client.post(f'/api/tasks/{tid}/execute'), 409, 'approval_expired')
    assert money(db) == {'holds': 0, 'receipts': 0}
    view = ok(client.get(f'/api/tasks/{tid}'))
    assert view['approval']['status'] == 'expired' and view['next_actions'] == ['request_approval']


def test_allowance_revoked_mid_flow_voids_the_used_approval(env):
    e = env
    client, db = e['client'], e['db']
    tid, _, deal_id = approved(e)
    e['ledger'].revoked = True
    detail = refused(client.post(f'/api/tasks/{tid}/execute'), 409, 'invalid_state')
    assert 'AMOUNT_EXCEEDS_ALLOWANCE' in detail['message']
    assert money(db) == {'holds': 0, 'receipts': 0}
    assert one(db, 'SELECT state FROM deals WHERE deal_id=?', deal_id)['state'] == 'AGREED'
    view = ok(client.get(f'/api/tasks/{tid}'))
    # The consumed cake approval is void (nothing was paid): approve again instead of a dead "execute".
    assert view['approval']['status'] == 'expired' and view['next_actions'] == ['request_approval']
    assert any(ev['detail'] == 'The payment did not go through; approve again'
               for ev in ok(client.get(f'/api/tasks/{tid}/timeline'))['events'])
    e['ledger'].revoked = False  # allowance granted again
    e['now'][0] += timedelta(seconds=1)
    ok(client.post(f'/api/tasks/{tid}/approval'))
    ok(client.post(f'/api/tasks/{tid}/approval/approve'))
    ok(client.post(f'/api/tasks/{tid}/execute'))
    assert money(db) == {'holds': 1, 'receipts': 1}


# ----- Zepto: cart changed after approval, emptied, session lost --------------------------------------------
@pytest.mark.parametrize('change', ['price', 'stock', 'emptied'])
def test_zepto_cart_changed_after_approval_stops_everything_and_reprompts(env, change):
    e = env
    client, db, double = e['client'], e['db'], e['double']
    tid, _, deal_id = approved(e)
    key = sorted(double.cart)[0]
    if change == 'price':  # the store reprices an item
        name, price = double.catalog[key]
        double.catalog[key] = (name, price + 500)
    elif change == 'stock':  # one item went out of stock and dropped out of the cart
        double.cart.pop(key)
    else:  # emptied in the Zepto app
        double.cart.clear()
    refused(client.post(f'/api/tasks/{tid}/execute'), 409, 'approval_mismatch')
    assert money(db) == {'holds': 0, 'receipts': 0}
    assert one(db, 'SELECT state FROM deals WHERE deal_id=?', deal_id)['state'] == 'AGREED'
    with db.tx() as c:
        reasons = [loads(r['payload']).get('reason') for r in c.all("SELECT payload FROM events WHERE kind='approval.expired'")]
    assert 'content_changed' in reasons  # the hash was recomputed from the fresh cart
    view = ok(client.get(f'/api/tasks/{tid}'))
    assert view['approval']['status'] == 'expired' and view['next_actions'] == ['request_approval']
    e['now'][0] += timedelta(seconds=1)
    view = ok(client.post(f'/api/tasks/{tid}/approval'))
    assert [c['scope'] for c in view['approval']['components']] == (['cake_deal'] if change == 'emptied'
                                                                     else ['cake_deal', 'zepto_cart'])
    ok(client.post(f'/api/tasks/{tid}/approval/approve'))
    ok(client.post(f'/api/tasks/{tid}/execute'))
    assert money(db) == {'holds': 1, 'receipts': 0 if change == 'emptied' else 1}
    assert not ORDER_TOOLS & set(double.names())


def test_zepto_session_expired_before_execute_moves_nothing(env):
    e = env
    client, db, double = e['client'], e['db'], e['double']
    tid, _, _ = approved(e)
    double.expired = True
    detail = refused(client.post(f'/api/tasks/{tid}/execute'), 409, 'zepto_session_expired')
    assert detail['message'] == 'Your Zepto session expired; reconnect Zepto'
    assert money(db) == {'holds': 0, 'receipts': 0}
    double.expired = False
    ok(client.post(f'/api/tasks/{tid}/execute'))
    assert money(db) == {'holds': 1, 'receipts': 1}


@pytest.mark.parametrize('failure', ['session', 'cart'])
def test_zepto_failure_after_the_cake_hold_is_reported_not_hidden(env, failure):
    """Session lost (or cart changed) between the approval check and the Zepto step: the cake hold
    stands, no Zepto order or receipt exists, the timeline says so, and the next step is well defined."""
    e = env
    client, db, double = e['client'], e['db'], e['double']
    tid, _, deal_id = approved(e)
    original, views = type(double).tool, [0]

    def tool(name, arguments):
        result = original(double, name, arguments)
        if name == 'view_cart':
            views[0] += 1
            if views[0] == 2:  # after the checkout pre-check read, before the order gate's read
                if failure == 'session':
                    double.expired = True
                else:
                    key = sorted(double.cart)[0]
                    double.catalog[key] = (double.catalog[key][0], double.catalog[key][1] + 100)
        return result
    double.tool = tool
    code = 'zepto_session_expired' if failure == 'session' else 'approval_mismatch'
    refused(client.post(f'/api/tasks/{tid}/execute'), 409, code)
    del double.tool
    double.expired = False
    assert money(db) == {'holds': 1, 'receipts': 0}
    assert one(db, 'SELECT state FROM deals WHERE deal_id=?', deal_id)['state'] == 'HELD'
    stop = timeline_kinds(client, tid)['task.execute_partial']
    assert stop['title'] == 'Zepto step stopped' and 'the cake hold stands, no Zepto order was placed' in stop['detail']
    view = ok(client.get(f'/api/tasks/{tid}'))
    assert view['groups'][0]['lines'][0]['status'] == 'held' and view['receipts'] == []
    if failure == 'session':  # the cart approval is still good: reconnect and pay for the cart only
        assert 'execute' in view['next_actions']
    else:
        assert 'request_approval' in view['next_actions']
        ok(client.post(f'/api/tasks/{tid}/approval'))
        ok(client.post(f'/api/tasks/{tid}/approval/approve'))
    ok(client.post(f'/api/tasks/{tid}/execute'))
    assert money(db) == {'holds': 1, 'receipts': 1}
    assert not ORDER_TOOLS & set(double.names())


def test_payment_failed_or_pending_is_unreachable_in_test_mode(env):
    """UPI failure/pending can only happen after create_order/payment tools, which test mode never
    reaches: the receipt is a dry run and the store saw no order or payment call."""
    e = env
    client, double = e['client'], e['double']
    tid, _, _ = approved(e)
    view = ok(client.post(f'/api/tasks/{tid}/execute'))
    assert view['receipts'][0]['order_placed'] is False and view['receipts'][0]['mode'] == 'test'
    assert not ORDER_TOOLS & set(double.names())
    zepto = next(ev for ev in ok(client.get(f'/api/tasks/{tid}/timeline'))['events'] if ev['kind'] == 'zepto.receipt')
    assert zepto['title'] == 'Zepto order — dry run' and 'order not placed' in zepto['detail']


# ----- budget -------------------------------------------------------------------------------------------
def test_cart_grown_over_the_task_budget_cannot_be_approved_or_paid(env):
    e = env
    client, db = e['client'], e['db']
    tid, line = sourced(e)
    ok(client.post(f'/api/tasks/{tid}/lines/{line}/accept'))
    ok(client.post(f'/api/tasks/{tid}/cart/fill', json={}))
    ok(client.post(f'/api/tasks/{tid}/cart/items', json={'product_variant_id': 'pv-banner-led',
                                                         'store_product_id': 'sp-banner-led', 'quantity': 5}))
    detail = refused(client.post(f'/api/tasks/{tid}/approval'), 409, 'over_budget')
    assert '600000' not in detail['message'] and '6,000' not in detail['message']
    assert one(db, "SELECT count(*) n FROM events WHERE kind='approval.requested'")['n'] == 0
    ok(client.post(f'/api/tasks/{tid}/cart/items', json={'product_variant_id': 'pv-banner-led',
                                                         'store_product_id': 'sp-banner-led', 'quantity': 0}))
    view = ok(client.post(f'/api/tasks/{tid}/approval'))
    assert view['approval']['budget_remaining_after_paise'] >= 0

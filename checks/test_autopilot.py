"""Autopilot: a task runs to "done" with no clicks, or stops once for a human approval (A2/A3)."""
from datetime import timedelta

import pytest

from checks.test_a_guardrails import STEP
from checks.test_i_task_flow import BUYER, REQUEST, give_credits, make_world
from marketplace.onboarding import OnboardingService


@pytest.fixture
def world():
    with make_world('ledger') as w:
        yield w


def guard(w, **step):
    OnboardingService(w.db, clock=lambda: w.now[0]).save_step(BUYER, 'guardrails', {**STEP, **step})


def pilot(w, svc=None):
    from marketplace.autopilot import Autopilot

    def tick():  # each autopilot event one second later, so their order is unambiguous (the test clock is fixed)
        w.now[0] += timedelta(seconds=1)
        return w.now[0]
    return Autopilot(svc or w.service(), w.db, clock=tick)


def kinds(w, tid):
    with w.db.tx() as c:
        return [r['kind'] for r in c.all("SELECT kind FROM events WHERE aggregate_id=? AND kind LIKE ? "
                                         "ORDER BY created_at, event_id", (tid, 'autopilot.%'))]


def create(w, svc, text=REQUEST):
    return svc.create(BUYER, text)['task_id']


def trusted(w, **extra):
    guard(w, **{'approval_mode': 'trusted_within_limits', 'auto_approve_under_paise': 600000,
                'per_order_cap_paise': 600000, 'per_item_cap_paise': 600000,
                'ask_new_merchants': False, **extra})


def test_party_runs_to_done_without_clicks(world):
    w = world
    give_credits(w.db)
    trusted(w)
    svc = w.service()
    tid = create(w, svc)
    view = pilot(w, svc).run(tid)
    assert 'autopilot.done' in kinds(w, tid)
    s = view['summary']
    bought = {b['kind'] for b in s['bought']}
    assert bought == {'deal', 'store'} and s['total_paise'] == sum(b['amount_paise'] for b in s['bought'])
    assert s['charged_by'] == 'stripe_sandbox'
    assert all(r['status'] == 'succeeded' for r in view['receipts'])


def test_over_auto_limit_waits_for_one_approval(world):
    w = world
    give_credits(w.db)
    guard(w, approval_mode='approve_final')
    svc = w.service()
    tid = create(w, svc)
    view = pilot(w, svc).run(tid)
    assert kinds(w, tid)[-1] == 'autopilot.awaiting_approval'
    assert view['approval']['status'] == 'pending' and view['receipts'] == []
    assert w.fake.calls_for('payment_intents') == []


def test_approve_pays_and_finishes(world):
    w = world
    give_credits(w.db)
    guard(w, approval_mode='approve_final')
    svc = w.service()
    tid = create(w, svc)
    ap = pilot(w, svc)
    ap.run(tid)
    svc.decide(tid, True)
    view = ap.after_approval(tid)
    assert kinds(w, tid)[-1] == 'autopilot.done' and view['summary']['bought']


def test_expired_approval_asks_again(world):
    w = world
    give_credits(w.db)
    guard(w, approval_mode='approve_final')
    svc = w.service()
    tid = create(w, svc)
    ap = pilot(w, svc)
    ap.run(tid)
    svc.decide(tid, True)
    w.now[0] += timedelta(days=1)  # well past the approval's lifetime
    view = ap.after_approval(tid)
    assert kinds(w, tid)[-1] == 'autopilot.awaiting_approval' and view['approval']['status'] == 'pending'
    assert view['receipts'] == []


def test_walk_away_line_is_skipped_not_charged(world):
    w = world
    give_credits(w.db)
    # a per-order cap below every cake ask: the buyer agent walks away from each seller
    trusted(w, auto_approve_under_paise=100000, per_order_cap_paise=100000, per_item_cap_paise=100000)
    svc = w.service()
    tid = create(w, svc)
    view = pilot(w, svc).run(tid)
    skipped = view['summary']['skipped']
    assert any('cake' in s['title'] for s in skipped)
    assert all(b['kind'] == 'store' for b in view['summary']['bought'])


def test_out_of_credits_stops_cleanly(world):
    w = world  # no credits given
    trusted(w)
    svc = w.service()
    tid = create(w, svc)
    pilot(w, svc).run(tid)
    assert kinds(w, tid)[-1] == 'autopilot.stopped'
    with w.db.tx() as c:
        row = c.one("SELECT payload FROM events WHERE aggregate_id=? AND kind='autopilot.stopped'", (tid,))
    assert 'out_of_credits' in str(row['payload'])
    assert w.fake.calls_for('payment_intents') == []


def test_groceries_only_skips_sourcing(world):
    w = world
    give_credits(w.db)
    trusted(w)
    svc = w.service()
    tid = create(w, svc, 'milk and ghee for the house')
    view = pilot(w, svc).run(tid)
    assert 'autopilot.done' in kinds(w, tid)
    assert {b['kind'] for b in view['summary']['bought']} == {'store'}


def test_real_payment_mode_never_autopays(world):
    w = world
    give_credits(w.db)
    trusted(w)
    svc = w.service()
    tid = create(w, svc)
    real = svc.settings
    svc.settings = lambda task: {**real(task), 'payment_mode': 'real'}  # the server refuses enabling it for real
    pilot(w, svc).run(tid)
    assert 'autopilot.done' not in kinds(w, tid)
    assert w.fake.calls_for('payment_intents') == []


def test_resume_stuck_marks_restart(world):
    from marketplace.db import event
    w = world
    svc = w.service()
    tid = create(w, svc)
    with w.db.tx() as c:
        event(c, tid, 'autopilot.started', {}, w.now[0])
    assert pilot(w, svc).resume_stuck() == 1
    assert kinds(w, tid)[-1] == 'autopilot.stopped'
    assert pilot(w, svc).resume_stuck() == 0


def test_view_shows_party_budget_and_item_share_not_monthly_cap(world):
    w = world
    svc = w.service()
    tid = create(w, svc)
    view = svc.view(tid)
    assert view['budget']['total_paise'] == STEP['party_budget_paise'] == 600000  # not the monthly cap
    local = view['groups'][0]['lines'][0]
    assert local['budget_share_paise'] == STEP['per_item_cap_paise']
    assert all(l['budget_share_paise'] == STEP['per_item_cap_paise'] for l in view['groups'][1]['lines'])
    assert view['agent']['negotiator'] is None  # no negotiation has run yet

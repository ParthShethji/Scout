"""A3 guardrails engine: pure evaluate, IST month spend from agent_payments, fail-closed re-check."""
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from marketplace.approvals import ApprovalService
from marketplace.db import isolated_database
from marketplace.guardrails import (
    Decision, Guardrails, GuardrailsRefused, SpendSnapshot, check, month_bounds, ensure_payable, evaluate, load, spend_snapshot)
from marketplace.onboarding import GuardrailsMissing, OnboardingService

NOW = datetime(2026, 12, 11, 10, 0, tzinfo=timezone.utc)
STEP = {'party_budget_paise': 600000, 'per_item_cap_paise': 300000, 'approval_mode': 'approve_final',
        'payment_mode': 'test', 'per_order_cap_paise': 300000, 'monthly_cap_paise': 1000000}


def g(**kw):
    base = dict(monthly_cap_paise=1000000, per_order_cap_paise=300000, per_merchant_cap_paise=500000,
                auto_approve_under_paise=200000)
    return Guardrails(**{**base, **kw})


def snap(**kw):
    return SpendSnapshot(**{'known_merchants': {'shop'}, **kw})


def ev(guard=None, s=None, amount=100000, merchant='shop', category=None):
    return evaluate(guard or g(), s or snap(), amount_paise=amount, merchant=merchant, category=category)


# ----- pure evaluate -----------------------------------------------------------------
def test_within_limits_and_known_merchant_auto_approves():
    assert ev() == Decision(allowed=True, needs_human=False, reasons=[])


def test_over_monthly_cap():
    d = ev(s=snap(month_spent_paise=950000), amount=60000)
    assert not d.allowed and 'over_monthly_cap' in d.reasons


def test_exactly_at_monthly_cap_is_allowed():
    assert ev(s=snap(month_spent_paise=900000), amount=100000).allowed


def test_over_order_cap():
    d = ev(amount=300001)
    assert not d.allowed and 'over_order_cap' in d.reasons


def test_over_merchant_cap():
    d = ev(s=snap(merchant_spent_paise={'shop': 450000}), amount=60000)
    assert not d.allowed and d.reasons == ['over_merchant_cap']


def test_blocked_category():
    d = ev(g(blocked_categories=['alcohol']), category='alcohol')
    assert not d.allowed and d.reasons == ['blocked_category']
    assert ev(g(blocked_categories=['alcohol']), category='cake').allowed


def test_new_merchant_needs_human_but_is_allowed():
    d = ev(merchant='stranger')
    assert d.allowed and d.needs_human and d.reasons == ['new_merchant']
    assert not ev(g(ask_new_merchants=False), merchant='stranger').needs_human


def test_above_auto_approve_needs_human():
    d = ev(amount=250000)
    assert d.allowed and d.needs_human and d.reasons == ['above_auto_approve']
    assert ev(g(auto_approve_under_paise=250000), amount=250000).needs_human is False


def test_default_auto_approve_zero_always_asks():
    d = ev(Guardrails(monthly_cap_paise=10, per_order_cap_paise=10, per_merchant_cap_paise=10), amount=1)
    assert d.reasons == ['above_auto_approve']


def test_hard_reason_is_not_needs_human():
    d = ev(amount=400000, merchant='stranger')
    assert not d.allowed and not d.needs_human and 'over_order_cap' in d.reasons


def test_model_validation():
    with pytest.raises(ValueError):
        g(per_order_cap_paise=2000000)
    with pytest.raises(ValueError):
        g(auto_approve_under_paise=300001)
    with pytest.raises(ValueError):
        g(monthly_cap_paise=1.5)


# ----- database ----------------------------------------------------------------------
@pytest.fixture(scope='module')
def db():
    with isolated_database() as database:
        yield database


def buyer(db, **step):
    b = 'buyer-' + uuid4().hex[:12]
    svc = OnboardingService(db)
    svc.create(b)
    svc.save_step(b, 'guardrails', {**STEP, **step})
    return b


def pay(db, b, merchant, paise, at, status='succeeded', refunded_at=None):
    with db.tx() as c:
        c.execute('INSERT INTO agent_payments (payment_intent_id,buyer_id,approval_id,merchant,amount_paise,'
                  'amount_cents,status,created_at,refunded_at) VALUES (?,?,?,?,?,?,?,?,?)',
                  ('pi_' + uuid4().hex, b, 'apv_' + uuid4().hex, merchant, paise, 1, status, at, refunded_at))


def test_load_reads_current_guardrails(db):
    b = buyer(db)
    with db.tx() as c:
        got = load(c, b)
    assert (got.monthly_cap_paise, got.per_order_cap_paise) == (1000000, 300000)
    assert got.per_merchant_cap_paise == 1000000 and got.ask_new_merchants is True


def test_snapshot_counts_succeeded_this_ist_month_only(db):
    b = buyer(db)
    pay(db, b, 'shop', 1000, NOW - timedelta(days=1))
    pay(db, b, 'shop', 2000, NOW - timedelta(hours=1))
    pay(db, b, 'other', 4000, NOW - timedelta(hours=2))
    pay(db, b, 'shop', 8000, NOW - timedelta(days=2), status='declined')
    with db.tx() as c:
        s = spend_snapshot(c, b, NOW)
    assert s.month_spent_paise == 7000 and s.merchant_spent_paise == {'shop': 3000, 'other': 4000}
    assert s.known_merchants == {'shop', 'other'}


def test_month_boundary_is_ist_not_utc(db):
    b = buyer(db)
    # 2026-11-30 19:00 UTC = 2026-12-01 00:30 IST: counts for December.
    pay(db, b, 'shop', 100, datetime(2026, 11, 30, 19, 0, tzinfo=timezone.utc))
    # 2026-11-30 18:00 UTC = 2026-11-30 23:30 IST: November.
    pay(db, b, 'shop', 10, datetime(2026, 11, 30, 18, 0, tzinfo=timezone.utc))
    with db.tx() as c:
        dec = spend_snapshot(c, b, datetime(2026, 12, 15, tzinfo=timezone.utc))
        nov = spend_snapshot(c, b, datetime(2026, 11, 30, 18, 20, tzinfo=timezone.utc))
        jan = spend_snapshot(c, b, datetime(2026, 12, 31, 19, 0, tzinfo=timezone.utc))  # already 1 Jan in IST
    assert dec.month_spent_paise == 100 and nov.month_spent_paise == 10
    assert jan.month_spent_paise == 0
    assert dec.known_merchants == {'shop'}  # known merchants are all-time


def test_refunded_payments_are_excluded(db):
    b = buyer(db)
    pay(db, b, 'shop', 5000, NOW - timedelta(hours=1), status='refunded', refunded_at=NOW)
    pay(db, b, 'late', 7000, NOW - timedelta(hours=1), refunded_at=NOW)  # succeeded row later refunded
    with db.tx() as c:
        s = spend_snapshot(c, b, NOW)
        d = check(c, b, amount_paise=1000, merchant='shop', category=None, now=NOW)
    assert s.month_spent_paise == 0 and s.known_merchants == set()
    assert d.reasons == ['new_merchant', 'above_auto_approve']


def test_no_guardrails_fails_closed(db):
    b = 'buyer-' + uuid4().hex[:12]
    OnboardingService(db).create(b)
    with db.tx() as c:
        with pytest.raises(GuardrailsMissing):
            load(c, b)
        with pytest.raises(GuardrailsMissing):
            load(c, 'no-such-buyer')
        d = check(c, b, amount_paise=1, merchant='shop', category=None, now=NOW)
    assert d == Decision(allowed=False, needs_human=False, reasons=['guardrails_missing'])
    with pytest.raises(GuardrailsRefused) as refused:
        ensure_payable(db, b, amount_paise=1, merchant='shop', human_approved=True, now=NOW)
    assert refused.value.reasons == ['guardrails_missing']


def test_pay_rechecks_current_guardrails(db):
    b = buyer(db)
    pay(db, b, 'shop', 100, NOW - timedelta(days=1))
    ensure_payable(db, b, amount_paise=250000, merchant='shop', human_approved=True, now=NOW)  # at approval time: fine
    OnboardingService(db).save_step(b, 'guardrails', {**STEP, 'per_order_cap_paise': 200000})  # user lowers cap
    with pytest.raises(GuardrailsRefused) as refused:
        ensure_payable(db, b, amount_paise=250000, merchant='shop', human_approved=True, now=NOW)
    assert refused.value.reasons[0] == 'over_order_cap'
    with db.tx() as c:
        assert not check(c, b, amount_paise=250000, merchant='shop', category=None, now=NOW).allowed


def test_pay_recheck_counts_spend_made_since_approval(db):
    b = buyer(db)
    ensure_payable(db, b, amount_paise=250000, merchant='shop', human_approved=True, now=NOW)
    pay(db, b, 'shop', 900000, NOW - timedelta(minutes=1))
    with pytest.raises(GuardrailsRefused) as refused:
        ensure_payable(db, b, amount_paise=250000, merchant='shop', human_approved=True, now=NOW)
    assert 'over_monthly_cap' in refused.value.reasons


def test_human_approved_new_merchant_still_payable(db):
    b = buyer(db)
    ensure_payable(db, b, amount_paise=250000, merchant='brand-new', human_approved=True, now=NOW)  # only needs_human reasons


def test_policy_approval_cannot_pay_new_merchant_or_above_auto_approve(db):
    b = buyer(db, auto_approve_under_paise=100000)
    with pytest.raises(GuardrailsRefused) as new:
        ensure_payable(db, b, amount_paise=50000, merchant='brand-new', now=NOW, human_approved=False)
    assert new.value.reasons == ['new_merchant']
    pay(db, b, 'shop', 100, NOW - timedelta(days=1))
    with pytest.raises(GuardrailsRefused) as big:
        ensure_payable(db, b, amount_paise=250000, merchant='shop', now=NOW, human_approved=False)
    assert big.value.reasons == ['above_auto_approve']
    ensure_payable(db, b, amount_paise=50000, merchant='shop', now=NOW, human_approved=False)


def test_ensure_payable_uses_callers_transaction_and_sees_its_uncommitted_spend(db):
    b = buyer(db)
    with db.tx() as c:  # one tx, like the settlement hold: no second transaction is opened (it would deadlock)
        ensure_payable(db, b, amount_paise=250000, merchant='shop', now=NOW, human_approved=True, conn=c)
        c.execute('INSERT INTO agent_payments (payment_intent_id,buyer_id,approval_id,merchant,amount_paise,'
                  "amount_cents,status,created_at) VALUES ('pi_x',?,'apv_x','shop',900000,1,'succeeded',?)", (b, NOW))
        with pytest.raises(GuardrailsRefused) as refused:
            ensure_payable(db, b, amount_paise=250000, merchant='shop', now=NOW, human_approved=True, conn=c)
    assert 'over_monthly_cap' in refused.value.reasons


def test_naive_now_is_rejected(db):
    with pytest.raises(ValueError):
        month_bounds(datetime(2026, 12, 11, 10, 0))
    with pytest.raises(ValueError):
        ensure_payable(db, 'x', amount_paise=1, merchant='shop', now=datetime(2026, 12, 11), human_approved=True)


def test_blocked_category_fires_from_saved_onboarding_data(db):
    b = buyer(db, blocked_categories=['alcohol'], ask_new_merchants=False, auto_approve_under_paise=100000,
              per_merchant_cap_paise=400000)
    with db.tx() as c:
        got = load(c, b)
        d = check(c, b, amount_paise=50000, merchant='shop', category='alcohol', now=NOW)
        ok = check(c, b, amount_paise=50000, merchant='shop', category='cake', now=NOW)
    assert got.blocked_categories == ['alcohol'] and got.per_merchant_cap_paise == 400000
    assert got.ask_new_merchants is False and got.auto_approve_under_paise == 100000
    assert d.reasons == ['blocked_category'] and not d.allowed
    assert ok == Decision(allowed=True, needs_human=False, reasons=[])


def test_onboarding_rejects_bad_new_fields(db):
    b = 'buyer-' + uuid4().hex[:12]
    svc = OnboardingService(db)
    svc.create(b)
    for bad in ({'auto_approve_under_paise': 300001}, {'auto_approve_under_paise': -1},
                {'per_merchant_cap_paise': 0}, {'per_merchant_cap_paise': 1000001},
                {'blocked_categories': 'alcohol'}, {'ask_new_merchants': 'no'}):
        with pytest.raises(ValueError):
            svc.save_step(b, 'guardrails', {**STEP, **bad})


def test_guardrails_never_in_public_events(db):
    b = buyer(db, per_order_cap_paise=271828, monthly_cap_paise=3141592)
    with db.tx() as c:
        check(c, b, amount_paise=999999, merchant='shop', category=None, now=NOW)
    with pytest.raises(GuardrailsRefused):
        ensure_payable(db, b, amount_paise=999999, merchant='shop', human_approved=True, now=NOW)
    with db.tx() as c:
        blob = ' '.join(str(r['payload']) for r in c.all('SELECT payload FROM events WHERE aggregate_id=?', (b,)))
    assert '271828' not in blob and '3141592' not in blob and 'cap_paise' not in blob


# ----- approval gate -----------------------------------------------------------------
def test_trusted_mode_escalates_when_monthly_cap_would_be_exceeded(db):
    b = buyer(db, approval_mode='trusted_within_limits')
    pay(db, b, 'shop', 950000, NOW - timedelta(hours=3))
    comp = {'scope': 'cake_deal', 'content_hash': 'a' * 64, 'total_paise': 100000,
            'summary': {'title': 'Cake', 'items': []}}
    req = ApprovalService(db, env={}).request(b, None, [comp], NOW)
    assert req['escalated'] and req['status'] == 'pending' and req['escalation_reason'] == 'over_monthly_cap'


def test_trusted_mode_with_defaults_escalates(db):
    b = buyer(db, approval_mode='trusted_within_limits')  # auto_approve 0, ask_new_merchants True
    comp = {'scope': 'cake_deal', 'content_hash': 'a' * 64, 'total_paise': 1000,
            'summary': {'title': 'Cake', 'items': []}}
    req = ApprovalService(db, env={}).request(b, None, [comp], NOW)
    assert req['escalated'] and req['status'] == 'pending' and req['escalation_reason'] == 'above_auto_approve'
    b2 = buyer(db, approval_mode='trusted_within_limits', auto_approve_under_paise=100000)
    req = ApprovalService(db, env={}).request(b2, None, [comp], NOW)
    assert req['status'] == 'pending' and req['escalation_reason'] == 'new_merchant'


def test_trusted_policy_approval_pays_when_merchant_known(db):
    b = buyer(db, approval_mode='trusted_within_limits', auto_approve_under_paise=100000, ask_new_merchants=False)
    pay(db, b, 'shop', 100, NOW - timedelta(days=1))
    comp = {'scope': 'cake_deal', 'content_hash': 'a' * 64, 'total_paise': 50000,
            'summary': {'title': 'Cake', 'items': []}}
    req = ApprovalService(db, env={}).request(b, None, [comp], NOW)
    assert req['status'] == 'approved' and not req['escalated']
    ensure_payable(db, b, amount_paise=50000, merchant='shop', now=NOW, human_approved=False)

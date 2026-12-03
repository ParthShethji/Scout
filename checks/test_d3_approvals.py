"""W4 approval gate against a unique temporary Supabase schema (never the application schema)."""
import hashlib
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from marketplace.approvals import (
    Approval, ApprovalConsumed, ApprovalError, ApprovalExpired, ApprovalMismatch, ApprovalNotPending,
    ApprovalRequired, ApprovalService, PaymentModeRefused, asks, check_component)
from marketplace.db import isolated_database, loads
from marketplace.onchain.hcs import build_message
from marketplace.zepto_order_gate import REAL_MODE_CONFIRMATION, REAL_MODE_FLAG

T0 = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
BUDGET, CAP = 600000, 300000
LIMITS = {'party_budget_paise': BUDGET, 'per_item_cap_paise': CAP, 'approval_mode': 'approve_final',
          'payment_mode': 'test'}
REAL_ENV = {REAL_MODE_FLAG: REAL_MODE_CONFIRMATION}


def h(text):
    return hashlib.sha256(text.encode()).hexdigest()


def comp(scope, total, tag='v1'):
    return {'scope': scope, 'content_hash': h(scope + tag), 'total_paise': total,
            'summary': {'title': scope, 'items': [{'title': 'Balloons', 'quantity': 2}]}}


def party():
    return 'party-' + uuid4().hex[:12]


@pytest.fixture(scope='module')
def db():
    with isolated_database() as database:
        yield database


@pytest.fixture
def gate(db):
    return ApprovalService(db, guardrails=lambda c, p: dict(LIMITS), env={})


def events(db, *ids):
    with db.tx() as c:
        rows = c.all("SELECT aggregate_id,kind,payload,created_at,event_id FROM events WHERE kind LIKE ?", ('approval.%',))
    return [r for r in rows if not ids or r['aggregate_id'] in ids]


# ----- pure helpers ---------------------------------------------------------------
def test_contract_codes_and_mode_policy():
    assert [e.code for e in (ApprovalRequired(), ApprovalMismatch(), ApprovalExpired(), ApprovalConsumed())] == [
        'approval_required', 'approval_mismatch', 'approval_expired', 'approval_consumed']
    assert all(issubclass(e, ApprovalError) for e in (ApprovalRequired, ApprovalMismatch, ApprovalExpired))
    assert asks('approve_each') == {'per_selection': True, 'before_payment': True}
    assert asks('approve_final') == {'per_selection': False, 'before_payment': True}
    assert asks('trusted_within_limits')['before_payment'] is False
    Approval('a', 'p', 'zepto_cart', h('x'), 1, 'approve_final', T0, T0)  # contract positional order


@pytest.mark.parametrize('bad', [
    {'scope': 'Zepto Cart', 'content_hash': h('x'), 'total_paise': 1},
    {'scope': 'zepto_cart', 'content_hash': 'abc', 'total_paise': 1},
    {'scope': 'zepto_cart', 'content_hash': h('x'), 'total_paise': -1},
    {'scope': 'zepto_cart', 'content_hash': h('x'), 'total_paise': 1, 'summary': {'budget_left': 5}},
    {'scope': 'zepto_cart', 'content_hash': h('x'), 'total_paise': 1, 'summary': {'deliver_to': 'a@okaxis'}},
    {'scope': 'zepto_cart', 'content_hash': h('x'), 'total_paise': 1, 'summary': {'contact': '9876543210'}},
])
def test_components_are_validated_and_private_summaries_refused(bad):
    with pytest.raises(ValueError):
        check_component(bad)


# ----- approve_final: one click covers cake + cart --------------------------------
def test_approve_final_single_click_issues_one_approval_per_component(gate, db):
    p = party()
    req = gate.request(p, None, [comp('cake_deal', 205000), comp('zepto_cart', 84000)], T0)
    assert req['mode'] == 'approve_final' and req['status'] == 'pending' and req['approvals'] == []
    assert req['total_paise'] == 289000 and req['budget_remaining_paise'] == BUDGET - 289000
    with pytest.raises(ApprovalRequired):
        gate.require(party_id=p, scope='zepto_cart', content_hash=h('zepto_cartv1'), total_paise=84000, now=T0)
    done = gate.approve(req['request_id'], T0 + timedelta(minutes=1))
    assert done['status'] == 'approved' and {a['scope'] for a in done['approvals']} == {'cake_deal', 'zepto_cart'}
    cake = gate.require(party_id=p, scope='cake_deal', content_hash=h('cake_dealv1'), total_paise=205000,
                        now=T0 + timedelta(minutes=2))
    assert cake.approved_by == 'human' and cake.mode == 'approve_final' and cake.request_id == req['request_id']
    with pytest.raises(ApprovalNotPending):
        gate.approve(req['request_id'], T0 + timedelta(minutes=2))


def test_hash_or_total_change_is_a_mismatch_and_invalidates(gate):
    p = party()
    gate.approve(gate.request(p, 'approve_final', [comp('zepto_cart', 84000)], T0)['request_id'], T0)
    with pytest.raises(ApprovalMismatch):  # Zepto price changed after approval
        gate.require(party_id=p, scope='zepto_cart', content_hash=h('zepto_cartv1'), total_paise=85000, now=T0)
    with pytest.raises(ApprovalExpired):  # the old approval is gone for good: re-prompt
        gate.require(party_id=p, scope='zepto_cart', content_hash=h('zepto_cartv1'), total_paise=84000, now=T0)
    gate.approve(gate.request(p, None, [comp('zepto_cart', 84000, 'v2')], T0)['request_id'], T0)
    with pytest.raises(ApprovalMismatch):  # stock changed: different cart hash
        gate.require(party_id=p, scope='zepto_cart', content_hash=h('zepto_cartv3'), total_paise=84000, now=T0)


def test_expiry_and_single_use(gate, db):
    p = party()
    req = gate.request(p, None, [comp('zepto_cart', 84000), comp('cake_deal', 205000)], T0)
    gate.approve(req['request_id'], T0)
    a = gate.require(party_id=p, scope='zepto_cart', content_hash=h('zepto_cartv1'), total_paise=84000, now=T0)
    gate.consume(a.approval_id, now=T0 + timedelta(minutes=1))
    with pytest.raises(ApprovalConsumed):
        gate.consume(a.approval_id, now=T0 + timedelta(minutes=1))
    with pytest.raises(ApprovalConsumed):
        gate.require(party_id=p, scope='zepto_cart', content_hash=h('zepto_cartv1'), total_paise=84000,
                     now=T0 + timedelta(minutes=1))
    late = T0 + timedelta(minutes=11)
    with pytest.raises(ApprovalExpired):
        gate.require(party_id=p, scope='cake_deal', content_hash=h('cake_dealv1'), total_paise=205000, now=late)
    kinds = [e['kind'] for e in events(db, *(x['approval_id'] for x in gate.get(req['request_id'], late)['approvals']))]
    assert kinds.count('approval.consumed') == 1 and kinds.count('approval.expired') == 1
    with pytest.raises(ApprovalRequired):
        gate.consume('apv_unknown', now=T0)


def test_pending_request_expires_and_reject(gate, db):
    p = party()
    stale = gate.request(p, None, [comp('cake_deal', 205000)], T0)
    with pytest.raises(ApprovalExpired):
        gate.approve(stale['request_id'], T0 + timedelta(minutes=10))
    assert gate.get(stale['request_id'], T0)['status'] == 'expired'  # the expiry event was committed
    rejected = gate.reject(gate.request(p, None, [comp('cake_deal', 205000)], T0)['request_id'], T0)
    assert rejected['status'] == 'rejected' and rejected['approvals'] == []
    with pytest.raises(ApprovalRequired):
        gate.require(party_id=p, scope='cake_deal', content_hash=h('cake_dealv1'), total_paise=205000, now=T0)
    with pytest.raises(LookupError):
        gate.get('apr_missing', T0)


def test_sweep_records_expiry_once(gate, db):
    p = party()
    gate.request(p, None, [comp('cake_deal', 1000)], T0)
    gate.approve(gate.request(p, None, [comp('zepto_cart', 1000)], T0)['request_id'], T0)
    assert gate.expire(T0 + timedelta(hours=1)) >= 2
    assert gate.expire(T0 + timedelta(hours=1)) == 0


# ----- approve_each ---------------------------------------------------------------
def test_approve_each_asks_per_selection_then_again_before_paying(gate):
    p = party()
    with pytest.raises(ValueError):
        gate.request(p, 'approve_each', [comp('select:cake_offer', 205000), comp('select:decor', 84000)], T0)
    pick = gate.request(p, 'approve_each', [comp('select:cake_offer', 205000)], T0)
    gate.approve(pick['request_id'], T0)
    with pytest.raises(ApprovalRequired):  # a selection approval does not cover payment
        gate.require(party_id=p, scope='cake_deal', content_hash=h('cake_dealv1'), total_paise=205000, now=T0)
    pay = gate.request(p, 'approve_each', [comp('cake_deal', 205000), comp('zepto_cart', 84000)], T0)
    assert pay['mode'] == 'approve_each' and pay['status'] == 'pending'


# ----- trusted_within_limits ------------------------------------------------------
def test_trusted_auto_approves_within_limits_with_policy(gate):
    p = party()
    req = gate.request(p, 'trusted_within_limits', [comp('cake_deal', 205000), comp('zepto_cart', 84000)], T0)
    assert req['status'] == 'approved' and req['escalated'] is False
    assert {a['approved_by'] for a in req['approvals']} == {'policy'}
    a = gate.require(party_id=p, scope='zepto_cart', content_hash=h('zepto_cartv1'), total_paise=84000, now=T0)
    assert a.mode == 'trusted_within_limits'


@pytest.mark.parametrize('components, reason', [
    ([comp('cake_deal', CAP + 1)], 'over_item_ceiling'),
    ([comp('cake_deal', CAP), comp('zepto_cart', CAP), comp('extra', 1)], 'over_party_total'),
])
def test_trusted_escalates_over_cap_or_budget(gate, components, reason):
    req = gate.request(party(), 'trusted_within_limits', components, T0)
    assert req['status'] == 'pending' and req['escalated'] is True and req['escalation_reason'] == reason
    assert req['approvals'] == []
    assert gate.approve(req['request_id'], T0)['status'] == 'approved'  # the human can still approve


def test_trusted_counts_already_committed_spend(gate):
    p = party()
    first = gate.request(p, 'trusted_within_limits', [comp('cake_deal', 290000)], T0)
    gate.consume(first['approvals'][0]['approval_id'], now=T0)
    ok = gate.request(p, 'trusted_within_limits', [comp('zepto_cart', 290000)], T0)
    assert ok['status'] == 'approved'
    over = gate.request(p, 'trusted_within_limits', [comp('balloons', 30000)], T0)
    assert over['escalation_reason'] == 'over_party_total' and over['budget_remaining_paise'] < 0


def test_trusted_without_guardrails_escalates(db):
    gate = ApprovalService(db, guardrails=lambda c, p: None, env={})
    req = gate.request(party(), 'trusted_within_limits', [comp('cake_deal', 100)], T0)
    assert req['escalation_reason'] == 'no_guardrails' and req['budget_remaining_paise'] is None


def test_mode_defaults_from_onboarding_guardrails(db):
    from marketplace.onboarding import OnboardingService
    buyer = 'buyer-' + uuid4().hex[:12]
    onboarding = OnboardingService(db)
    onboarding.create(buyer)
    onboarding.save_step(buyer, 'guardrails', {**LIMITS, 'approval_mode': 'trusted_within_limits'})
    req = ApprovalService(db, env={}).request(buyer, None, [comp('cake_deal', 205000)], T0)
    assert req['mode'] == 'trusted_within_limits' and req['status'] == 'approved'


# ----- payment mode ---------------------------------------------------------------
def test_real_mode_needs_toggle_run_id_and_fresh_human_approval(db):
    with pytest.raises(PaymentModeRefused) as refused:
        ApprovalService(db, guardrails=lambda c, p: dict(LIMITS), env={}).request(
            party(), None, [comp('zepto_cart', 1)], T0, payment_mode='real', run_id='run-1')
    assert refused.value.code == 'real_mode_not_enabled'
    with pytest.raises(PaymentModeRefused) as ci:
        ApprovalService(db, env={**REAL_ENV, 'CI': 'true'}).require(
            party_id='p', scope='zepto_cart', content_hash=h('x'), total_paise=1, now=T0, payment_mode='real',
            run_id='run-1')
    assert ci.value.code == 'real_mode_forbidden_in_ci'
    gate = ApprovalService(db, guardrails=lambda c, p: dict(LIMITS), env=REAL_ENV)
    with pytest.raises(PaymentModeRefused):
        gate.request(party(), None, [comp('zepto_cart', 1)], T0, payment_mode='real')
    p = party()
    req = gate.request(p, 'trusted_within_limits', [comp('zepto_cart', 84000)], T0, payment_mode='real',
                       run_id='run-1')
    assert req['escalation_reason'] == 'real_mode_needs_human_approval'
    gate.approve(req['request_id'], T0)
    args = dict(party_id=p, scope='zepto_cart', content_hash=h('zepto_cartv1'), total_paise=84000, now=T0)
    assert gate.require(**args, payment_mode='real', run_id='run-1').payment_mode == 'real'
    with pytest.raises(ApprovalRequired):  # a new run needs a fresh approval
        gate.require(**args, payment_mode='real', run_id='run-2')
    with pytest.raises(ApprovalRequired):  # a real-mode approval is not a test-mode one
        gate.require(**args)


# ----- privacy --------------------------------------------------------------------
def test_events_carry_no_budget_or_cap_and_mirror_cleanly(gate, db):
    p = party()
    over = gate.request(p, 'trusted_within_limits', [comp('cake_deal', CAP + 7)], T0)
    gate.approve(over['request_id'], T0)
    a = gate.require(party_id=p, scope='cake_deal', content_hash=h('cake_dealv1'), total_paise=CAP + 7, now=T0)
    gate.consume(a.approval_id, now=T0)
    rows = events(db, over['request_id'], a.approval_id)
    assert {r['kind'] for r in rows} == {'approval.requested', 'approval.approved', 'approval.granted',
                                         'approval.consumed'}
    text = str([loads(r['payload']) for r in rows])
    for secret in (str(BUDGET), str(CAP), 'budget', 'per_item', 'over_item', 'escalation_reason'):
        assert secret not in text
    for row in rows:
        message = build_message(row).decode()
        assert str(BUDGET) not in message and str(CAP) not in message
    granted = next(r for r in rows if r['kind'] == 'approval.granted')
    pub = loads(build_message(granted).decode())['pub']
    assert pub['content_hash'] == h('cake_dealv1') and pub['amount'] == CAP + 7 and pub['status'] == 'approved'

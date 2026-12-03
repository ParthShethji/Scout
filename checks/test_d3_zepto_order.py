"""D3 W5: Zepto test-mode order path behind the approval gate. HTTP doubles only."""
import asyncio
import secrets
from datetime import datetime, timedelta, timezone

import pytest

pytest.importorskip('cryptography')

from checks.test_w5_zepto_cart import cart_setup
from commerce.discovery.providers import ProviderError
from marketplace.zepto_approval import SCOPE, Approval, ApprovalError, approval_code, approval_error
from marketplace.zepto_cart import ORDER_TOOLS, cart_hash
from marketplace.zepto_order_gate import (REAL_MODE_CONFIRMATION, REAL_MODE_DEFERRED, REAL_MODE_FLAG,
                                          ZeptoOrderGate, execute)

NOW = datetime(2026, 12, 5, 12, tzinfo=timezone.utc)
OPERATOR_ENV = {REAL_MODE_FLAG: REAL_MODE_CONFIRMATION}


class FakeApprovalGate:
    """In-memory stand-in for marketplace.approvals: latest approval per (party, scope)."""

    def __init__(self):
        self.approvals, self.consumed, self.log = {}, set(), []

    def approve(self, party_id, cart, *, now=NOW, ttl=timedelta(minutes=10), scope=SCOPE):
        approval = Approval(approval_id=secrets.token_hex(8), party_id=party_id, scope=scope,
                            content_hash=cart_hash(cart), total_paise=cart['subtotal_paise'],
                            mode='approve_final_cart', approved_at=now, expires_at=now + ttl)
        self.approvals[(party_id, scope)] = approval
        return approval

    def require(self, *, party_id, scope, content_hash, total_paise, now):
        self.log.append(('require', party_id, scope, content_hash, total_paise))
        approval = self.approvals.get((party_id, scope))
        if approval is None:
            raise approval_error('approval_required')
        if approval.approval_id in self.consumed:
            raise approval_error('approval_consumed')
        if approval.expires_at <= now:
            raise approval_error('approval_expired')
        if (approval.content_hash, approval.total_paise) != (content_hash, total_paise):
            raise approval_error('approval_mismatch')
        return approval

    def consume(self, approval_id, *, now):
        self.log.append(('consume', approval_id))
        if approval_id in self.consumed:
            raise approval_error('approval_consumed')
        self.consumed.add(approval_id)


def filled():
    conn, double, cart = cart_setup()
    current = asyncio.run(cart.update('alice', [
        dict(product_variant_id='pv-balloons', store_product_id='sp-balloons', quantity=2),
        dict(product_variant_id='pv-candles', store_product_id='sp-candles', quantity=1)]))
    return double, cart, current, FakeApprovalGate()


def run_execute(cart, gate, mode='test', env=None, now=NOW):
    return asyncio.run(execute('party-1', cart, gate, mode, owner='alice', env=env, now=now))


def assert_no_order_tools(double):
    assert not ORDER_TOOLS & set(double.names())
    assert set(double.names()) <= {'update_cart', 'view_cart'}


def test_dry_run_receipt_with_one_approval():
    double, cart, current, gate = filled()
    approval = gate.approve('party-1', current)
    receipt = run_execute(cart, gate)
    assert receipt['order_placed'] is False and receipt['mode'] == 'test'
    assert receipt['approval_id'] == approval.approval_id
    assert receipt['subtotal_paise'] == 2 * 9900 + 4500 == approval.total_paise
    assert receipt['cart_hash'] == cart_hash(current) == approval.content_hash
    assert gate.log == [('require', 'party-1', 'zepto_cart', cart_hash(current), 24300),
                        ('consume', approval.approval_id)]
    assert double.names()[-1] == 'view_cart'  # Live cart re-read at execute time.
    assert_no_order_tools(double)


def test_no_approval_is_refused_without_receipt():
    double, cart, current, gate = filled()
    with pytest.raises(ApprovalError) as error:
        run_execute(cart, gate)
    assert approval_code(error.value) == 'approval_required'
    gate.approve('party-other', current)  # Another party's approval does not count.
    with pytest.raises(ApprovalError, match='approval_required'):
        run_execute(cart, gate)
    assert [entry[0] for entry in gate.log] == ['require', 'require']
    assert_no_order_tools(double)


@pytest.mark.parametrize('change', ['added_item', 'price', 'stock_removed', 'emptied'])
def test_cart_changed_after_approval_is_mismatch(change):
    double, cart, current, gate = filled()
    gate.approve('party-1', current)
    if change == 'added_item':
        asyncio.run(cart.add('alice', 'pv-banner', 'sp-banner'))
    elif change == 'price':  # Price changed in the Zepto app.
        double.catalog[('pv-balloons', 'sp-balloons')] = ('Party Balloons', 10900)
    elif change == 'stock_removed':  # Item went out of stock and Zepto dropped it.
        double.cart.pop(('pv-candles', 'sp-candles'))
    else:  # User emptied the cart in the Zepto app.
        double.cart.clear()
    with pytest.raises(ApprovalError) as error:
        run_execute(cart, gate)
    assert error.value.code == 'approval_mismatch'
    assert not any(entry[0] == 'consume' for entry in gate.log)
    # Re-prompt: a fresh approval for the new live cart succeeds (unless nothing is left to order).
    live = asyncio.run(cart.view('alice'))
    gate.approve('party-1', live)
    if change == 'emptied':
        with pytest.raises(ProviderError, match='cart_not_approvable'):
            run_execute(cart, gate)
    else:
        assert run_execute(cart, gate)['cart_hash'] == cart_hash(live)
    assert_no_order_tools(double)


def test_consumed_and_expired_approvals_cannot_be_used():
    double, cart, current, gate = filled()
    gate.approve('party-1', current)
    run_execute(cart, gate)
    with pytest.raises(ApprovalError, match='approval_consumed'):
        run_execute(cart, gate)
    gate.approve('party-1', current, ttl=timedelta(minutes=1))
    with pytest.raises(ApprovalError, match='approval_expired'):
        run_execute(cart, gate, now=NOW + timedelta(minutes=2))
    assert_no_order_tools(double)


def test_real_mode_refused_and_order_tools_unreachable():
    double, cart, current, gate = filled()
    gate.approve('party-1', current)
    with pytest.raises(ProviderError, match='real_mode_forbidden_in_ci'):
        run_execute(cart, gate, 'real')  # This process is a test runner.
    with pytest.raises(ProviderError, match='real_mode_forbidden_in_ci'):
        run_execute(cart, gate, 'real', env={**OPERATOR_ENV, 'CI': 'true'})
    with pytest.raises(ProviderError, match='real_mode_not_enabled'):
        run_execute(cart, gate, 'real', env={})
    with pytest.raises(ProviderError, match=REAL_MODE_DEFERRED):  # Operator flag set: still deferred.
        run_execute(cart, gate, 'real', env=OPERATOR_ENV)
    test_gate = ZeptoOrderGate(cart)
    for name in sorted(ORDER_TOOLS):
        with pytest.raises(ProviderError, match='order_tools_disabled_in_test_mode'):
            asyncio.run(test_gate.call('alice', name, {'confirmOrder': True}, party_id='party-1', approvals=gate))
    assert gate.log == [] and not gate.consumed
    assert_no_order_tools(double)


def test_session_expired_is_explicit_and_consumes_nothing():
    double, cart, current, gate = filled()
    gate.approve('party-1', current)
    double.expired = True
    with pytest.raises(ProviderError, match='zepto_session_expired'):
        run_execute(cart, gate)
    assert gate.log == []
    double.expired = False
    assert run_execute(cart, gate)['order_placed'] is False

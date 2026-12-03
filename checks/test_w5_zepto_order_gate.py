"""W5 order/payment gate tests. Only the HTTP double is ever called; CI cannot reach real mode.

Approvals come from the approval-gate contract (marketplace.zepto_approval),
here an in-memory fake; the gate binds them to the exact live cart.
"""
import asyncio
import os
from datetime import datetime, timedelta, timezone

import pytest

pytest.importorskip('cryptography')

from checks.test_d3_zepto_order import FakeApprovalGate
from checks.test_w5_zepto_cart import cart_setup
from commerce.discovery.providers import ProviderError
from marketplace.zepto_approval import ApprovalError
from marketplace.zepto_cart import ORDER_TOOLS
from marketplace.zepto_order_gate import (REAL_MODE_CONFIRMATION, REAL_MODE_FLAG, PaymentMode,
                                          ZeptoOrderGate, dry_run_receipt, resolve_payment_mode)

OPERATOR_ENV = {REAL_MODE_FLAG: REAL_MODE_CONFIRMATION}  # Explicit dict; os.environ is never modified.


def filled():
    conn, double, cart = cart_setup()
    asyncio.run(cart.add('alice', 'pv-balloons', 'sp-balloons', 2))
    return conn, double, cart, asyncio.run(cart.view('alice'))


def call(gate, name, args, approvals, approval_id=None):
    return asyncio.run(gate.call('alice', name, args, party_id='party-1', approvals=approvals, approval_id=approval_id))


def test_order_tools_never_invoked_in_test_mode():
    conn, double, cart, current = filled()
    approvals = FakeApprovalGate()
    approval = approvals.approve('party-1', current)
    gates = [ZeptoOrderGate(cart), ZeptoOrderGate(cart, 'test', env=OPERATOR_ENV)]
    for gate in gates:
        assert gate.mode is PaymentMode.TEST
        for name in sorted(ORDER_TOOLS):
            for args in ({}, {'confirmOrder': True}, {'orderId': 'x'}):
                with pytest.raises(ProviderError, match='order_tools_disabled_in_test_mode'):
                    call(gate, name, args, approvals, approval.approval_id)
    assert set(double.names()) <= {'update_cart', 'view_cart'}
    assert not ORDER_TOOLS & set(double.names())
    assert approvals.log == []  # Refused before the gate or the cart is consulted.
    receipt = dry_run_receipt(current)
    assert receipt['order_placed'] is False and receipt['mode'] == 'test'
    assert receipt['subtotal_paise'] == 19800 and receipt['cart_hash'] == approval.content_hash
    assert not ORDER_TOOLS & set(double.names())


def test_real_mode_cannot_be_enabled_from_env_or_ci_by_default():
    assert REAL_MODE_FLAG not in os.environ
    assert resolve_payment_mode() is PaymentMode.TEST
    with pytest.raises(ProviderError, match='real_mode'):
        resolve_payment_mode('real')  # Current process: pytest is running, flag absent.
    with pytest.raises(ProviderError, match='real_mode_not_enabled'):
        resolve_payment_mode('real', env={})
    with pytest.raises(ProviderError, match='real_mode_not_enabled'):
        resolve_payment_mode('real', env={REAL_MODE_FLAG: '1'})
    for marker in ('CI', 'GITHUB_ACTIONS', 'PYTEST_CURRENT_TEST'):
        with pytest.raises(ProviderError, match='real_mode_forbidden_in_ci'):
            resolve_payment_mode('real', env={**OPERATOR_ENV, marker: 'true'})
    with pytest.raises(ProviderError, match='real_mode'):
        ZeptoOrderGate(None, 'real')


def test_real_mode_requires_matching_fresh_approval():
    conn, double, cart, current = filled()
    gate = ZeptoOrderGate(cart, 'real', env=OPERATOR_ENV)
    assert gate.mode is PaymentMode.REAL
    approvals = FakeApprovalGate()
    with pytest.raises(ApprovalError, match='approval_required'):
        call(gate, 'create_upi_reserve_pay_order', {'confirmOrder': True}, approvals)
    approvals.approve('party-1', current, now=datetime.now(timezone.utc) - timedelta(minutes=20))
    with pytest.raises(ApprovalError, match='approval_expired'):
        call(gate, 'create_upi_reserve_pay_order', {'confirmOrder': True}, approvals)
    approval = approvals.approve('party-1', current, now=datetime.now(timezone.utc))
    asyncio.run(cart.add('alice', 'pv-candles', 'sp-candles'))  # Cart changed after approval.
    with pytest.raises(ApprovalError, match='approval_mismatch'):
        call(gate, 'create_upi_reserve_pay_order', {'confirmOrder': True}, approvals)
    with pytest.raises(ProviderError, match='order_not_from_this_approval'):
        call(gate, 'get_order_detail', {'orderId': 'someone-elses'}, approvals, approval.approval_id)
    assert not approvals.consumed
    assert not ORDER_TOOLS & set(double.names())


def test_real_mode_happy_path_against_double_consumes_approval():
    conn, double, cart, current = filled()
    gate = ZeptoOrderGate(cart, 'real', env=OPERATOR_ENV)
    approvals = FakeApprovalGate()
    approval = approvals.approve('party-1', current, now=datetime.now(timezone.utc))
    assert call(gate, 'get_payment_methods', {}, approvals)['methods']
    assert not approvals.consumed  # Reading payment methods does not use up the approval.
    placed = call(gate, 'create_upi_reserve_pay_order', {'confirmOrder': True}, approvals)
    assert placed['orderId'] == double.order_id
    assert approvals.consumed == {approval.approval_id}
    with pytest.raises(ApprovalError, match='approval_consumed'):
        call(gate, 'create_upi_reserve_pay_order', {'confirmOrder': True}, approvals)
    status = call(gate, 'check_payment_status', {'orderId': double.order_id}, approvals, approval.approval_id)
    assert status['status'] == 'PENDING'
    assert double.names().count('create_upi_reserve_pay_order') == 1


def test_drifted_order_tool_is_disabled_and_empty_or_unpriced_cart_not_approvable():
    conn, double, cart, current = filled()
    double.drift = {'create_upi_reserve_pay_order'}
    gate = ZeptoOrderGate(cart, 'real', env=OPERATOR_ENV)
    approvals = FakeApprovalGate()
    approvals.approve('party-1', current, now=datetime.now(timezone.utc))
    with pytest.raises(ProviderError, match='schema_incompatible'):
        call(gate, 'create_upi_reserve_pay_order', {'confirmOrder': True}, approvals)
    assert 'create_upi_reserve_pay_order' not in double.names()
    double.drift = set()
    asyncio.run(cart.remove('alice', 'pv-balloons', 'sp-balloons'))
    empty = asyncio.run(cart.view('alice'))
    approvals.approve('party-1', empty, now=datetime.now(timezone.utc))  # Even a gate-approved empty cart.
    with pytest.raises(ProviderError, match='cart_not_approvable'):
        call(gate, 'create_upi_reserve_pay_order', {'confirmOrder': True}, approvals)
    double.cart_content = lambda: {'cartItems': [dict(productVariantId='pv', storeProductId='sp', quantity=1)]}
    with pytest.raises(ProviderError, match='cart_not_approvable'):  # Unpriced cart.
        call(gate, 'create_upi_reserve_pay_order', {'confirmOrder': True}, approvals)
    assert not ORDER_TOOLS & set(double.names())


def test_session_expired_in_real_mode_is_explicit():
    conn, double, cart, current = filled()
    double.expired = True
    gate = ZeptoOrderGate(cart, 'real', env=OPERATOR_ENV, clock=lambda: datetime.now(timezone.utc))
    approvals = FakeApprovalGate()
    approvals.approve('party-1', current, now=datetime.now(timezone.utc))
    with pytest.raises(ProviderError, match='zepto_session_expired'):
        call(gate, 'create_order', {}, approvals)
    assert approvals.log == []

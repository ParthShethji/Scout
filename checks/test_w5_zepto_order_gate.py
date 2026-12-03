"""W5 order/payment gate tests. Only the HTTP double is ever called; CI cannot reach real mode."""
import asyncio
import os
from datetime import datetime, timedelta, timezone

import pytest

pytest.importorskip('cryptography')

from checks.test_w5_zepto_cart import cart_setup
from commerce.discovery.providers import ProviderError
from marketplace.zepto_cart import ORDER_TOOLS
from marketplace.zepto_order_gate import (REAL_MODE_CONFIRMATION, REAL_MODE_FLAG, CartApproval, PaymentMode,
                                          ZeptoOrderGate, dry_run_receipt, resolve_payment_mode)

OPERATOR_ENV = {REAL_MODE_FLAG: REAL_MODE_CONFIRMATION}  # Explicit dict; os.environ is never modified.


def filled():
    conn, double, cart = cart_setup()
    asyncio.run(cart.add('alice', 'pv-balloons', 'sp-balloons', 2))
    return conn, double, cart, asyncio.run(cart.view('alice'))


def test_order_tools_never_invoked_in_test_mode():
    conn, double, cart, current = filled()
    approval = CartApproval.for_cart(current)
    gates = [ZeptoOrderGate(cart), ZeptoOrderGate(cart, 'test', env=OPERATOR_ENV)]
    for gate in gates:
        assert gate.mode is PaymentMode.TEST
        for name in sorted(ORDER_TOOLS):
            for args in ({}, {'confirmOrder': True}, {'orderId': 'x'}):
                with pytest.raises(ProviderError, match='order_tools_disabled_in_test_mode'):
                    asyncio.run(gate.call('alice', name, args, approval))
    assert set(double.names()) <= {'update_cart', 'view_cart'}
    assert not ORDER_TOOLS & set(double.names())
    receipt = dry_run_receipt(current)
    assert receipt['order_placed'] is False and receipt['mode'] == 'test'
    assert receipt['subtotal_paise'] == 19800 and receipt['cart_hash'] == approval.cart_hash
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
    with pytest.raises(ProviderError, match='approval_required'):
        asyncio.run(gate.call('alice', 'create_upi_reserve_pay_order', {'confirmOrder': True}, None))
    expired = CartApproval.for_cart(current, ttl=timedelta(seconds=-1))
    with pytest.raises(ProviderError, match='approval_expired'):
        asyncio.run(gate.call('alice', 'create_upi_reserve_pay_order', {'confirmOrder': True}, expired))
    approval = CartApproval.for_cart(current)
    asyncio.run(cart.add('alice', 'pv-candles', 'sp-candles'))  # Cart changed after approval.
    with pytest.raises(ProviderError, match='approval_cart_mismatch'):
        asyncio.run(gate.call('alice', 'create_upi_reserve_pay_order', {'confirmOrder': True}, approval))
    with pytest.raises(ProviderError, match='order_not_from_this_approval'):
        asyncio.run(gate.call('alice', 'get_order_detail', {'orderId': 'someone-elses'}, approval))
    assert not ORDER_TOOLS & set(double.names())


def test_real_mode_happy_path_against_double_consumes_approval():
    conn, double, cart, current = filled()
    gate = ZeptoOrderGate(cart, 'real', env=OPERATOR_ENV)
    approval = CartApproval.for_cart(current)
    assert asyncio.run(gate.call('alice', 'get_payment_methods', {}, approval))['methods']
    placed = asyncio.run(gate.call('alice', 'create_upi_reserve_pay_order', {'confirmOrder': True}, approval))
    assert placed['orderId'] == double.order_id
    with pytest.raises(ProviderError, match='approval_already_used'):
        asyncio.run(gate.call('alice', 'create_upi_reserve_pay_order', {'confirmOrder': True}, approval))
    status = asyncio.run(gate.call('alice', 'check_payment_status', {'orderId': double.order_id}, approval))
    assert status['status'] == 'PENDING'
    assert double.names().count('create_upi_reserve_pay_order') == 1


def test_drifted_order_tool_is_disabled_and_empty_or_unpriced_cart_not_approvable():
    conn, double, cart, current = filled()
    double.drift = {'create_upi_reserve_pay_order'}
    gate = ZeptoOrderGate(cart, 'real', env=OPERATOR_ENV)
    with pytest.raises(ProviderError, match='schema_incompatible'):
        asyncio.run(gate.call('alice', 'create_upi_reserve_pay_order', {'confirmOrder': True}, CartApproval.for_cart(current)))
    assert 'create_upi_reserve_pay_order' not in double.names()
    with pytest.raises(ProviderError, match='cart_not_approvable'):
        CartApproval.for_cart({'items': [], 'subtotal_paise': 0})
    with pytest.raises(ProviderError, match='cart_not_approvable'):
        CartApproval.for_cart({'items': [{'quantity': 1}], 'subtotal_paise': None})


def test_session_expired_in_real_mode_is_explicit():
    conn, double, cart, current = filled()
    double.expired = True
    gate = ZeptoOrderGate(cart, 'real', env=OPERATOR_ENV, clock=lambda: datetime.now(timezone.utc))
    with pytest.raises(ProviderError, match='zepto_session_expired'):
        asyncio.run(gate.call('alice', 'create_order', {}, CartApproval.for_cart(current)))

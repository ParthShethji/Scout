"""Payment-mode and approval gate for the Zepto order path.

Test mode (the default) cannot reach any order or payment tool. ``execute``
re-reads the live cart, asks the approval gate (marketplace.zepto_approval
contract) for an approval bound to the live cart hash and subtotal, returns a
dry-run receipt and consumes the approval. Nothing else is called.

Real mode needs an explicit operator flag and is refused in CI. The real-mode
payment method (payment link / UPI Reserve Pay / COD) has not been chosen, so
``execute`` refuses real mode outright. ``call`` is the reviewed low-level
boundary for order tools; no flow calls it, and it too needs real mode plus a
gate approval bound to the exact live cart.
"""
from __future__ import annotations

import enum
import os
from datetime import datetime, timezone

from commerce.discovery.providers import ProviderError
from marketplace.zepto_approval import SCOPE
from marketplace.zepto_cart import CONTRACT, ORDER_TOOLS, cart_hash, content_of, enabled_tools

REAL_MODE_FLAG = 'SCOUT_ZEPTO_REAL_ORDERS'
REAL_MODE_CONFIRMATION = 'i-approve-real-rupee-orders'
CI_MARKERS = ('CI', 'GITHUB_ACTIONS', 'BUILDKITE', 'GITLAB_CI', 'PYTEST_CURRENT_TEST')
PLACEMENT_TOOLS = frozenset({'get_payment_methods', 'create_order', 'create_upi_reserve_pay_order'})
ORDER_PLACING_TOOLS = frozenset({'create_order', 'create_upi_reserve_pay_order'})
STATUS_TOOLS = ORDER_TOOLS - PLACEMENT_TOOLS
REAL_MODE_DEFERRED = 'real_mode_payment_method_not_chosen'


class PaymentMode(enum.Enum):
    TEST = 'test'
    REAL = 'real'


def resolve_payment_mode(requested='test', env=None):
    """Real mode requires the request, the exact operator flag, and no CI/test runner."""
    env = os.environ if env is None else env
    if requested != PaymentMode.REAL.value:
        return PaymentMode.TEST
    if any(env.get(marker) for marker in CI_MARKERS):
        raise ProviderError('real_mode_forbidden_in_ci')
    if env.get(REAL_MODE_FLAG) != REAL_MODE_CONFIRMATION:
        raise ProviderError('real_mode_not_enabled')
    return PaymentMode.REAL


def dry_run_receipt(cart):
    """Test-mode outcome: what would be ordered. No order or payment tool is called."""
    return dict(mode=PaymentMode.TEST.value, order_placed=False, provider_id='zepto',
                items=[dict(i) for i in cart['items']], subtotal_paise=cart['subtotal_paise'],
                cart_hash=cart_hash(cart),
                notice='Dry run - order not placed. Fees and delivery charges are confirmed only by Zepto at checkout.')


def require_cart_approval(approvals, party_id, live, now):
    """Ask the gate for an approval bound to the live cart. Gate errors propagate unchanged."""
    if live['subtotal_paise'] is None:
        raise ProviderError('cart_not_approvable')
    approval = approvals.require(party_id=party_id, scope=SCOPE, content_hash=cart_hash(live),
                                 total_paise=live['subtotal_paise'], now=now)
    if not live['items']:  # Defensive: an empty cart is never an order, even if a gate approved one.
        raise ProviderError('cart_not_approvable')
    return approval


class ZeptoOrderGate:
    def __init__(self, cart, requested_mode='test', *, env=None, clock=None):
        # Resolved here, never accepted pre-built, so CI checks cannot be bypassed.
        self.cart, self.mode = cart, resolve_payment_mode(requested_mode, env)
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.orders = {}

    async def execute(self, owner, party_id, approvals, *, now=None):
        """Test mode: approved dry-run receipt. Real mode: refused until a payment method is chosen."""
        if self.mode is not PaymentMode.TEST:
            raise ProviderError(REAL_MODE_DEFERRED)
        live = await self.cart.view(owner)  # Fresh read; zepto_session_expired propagates.
        current = now or self.clock()
        approval = require_cart_approval(approvals, party_id, live, current)
        receipt = dry_run_receipt(live)
        approvals.consume(approval.approval_id, now=current)
        return {**receipt, 'approval_id': approval.approval_id}

    async def call(self, owner, name, arguments, *, party_id, approvals, approval_id=None, now=None):
        """Reviewed order-tool boundary. Real mode only; not wired into any flow."""
        if name not in ORDER_TOOLS:
            raise ProviderError('unsupported_capability')
        if self.mode is not PaymentMode.REAL:
            raise ProviderError('order_tools_disabled_in_test_mode')
        if name in STATUS_TOOLS and arguments.get('orderId') not in self.orders.get(approval_id, set()):
            raise ProviderError('order_not_from_this_approval')
        current = now or self.clock()

        async def steps(session, enabled):
            if name not in enabled:
                raise ProviderError('schema_incompatible')
            approval = None
            if name in PLACEMENT_TOOLS:
                live = await self.cart._call(session, enabled, 'view_cart', {})
                approval = require_cart_approval(approvals, party_id, live, current)
            from jsonschema import ValidationError, validate
            try:
                validate(arguments, CONTRACT[name]['inputSchema'])
            except ValidationError:
                raise ProviderError('invalid_provider_arguments') from None
            result = content_of(await session.rpc('tools/call', {'name': name, 'arguments': arguments}))
            return approval, result

        connection_id, session = await self.cart._session(owner)
        try:
            async with session:
                approval, result = await steps(session, enabled_tools(await session.tools()))
        except ProviderError as error:
            if error.code == 'authentication_required':
                raise ProviderError('zepto_session_expired') from None
            raise
        if name in ORDER_PLACING_TOOLS and arguments.get('confirmOrder') is True:
            # A placed order consumes the approval. orderId field name is UNVERIFIED.
            approvals.consume(approval.approval_id, now=current)
            if isinstance(result.get('orderId'), str):
                self.orders.setdefault(approval.approval_id, set()).add(result['orderId'])
        return result


async def execute(party_id, cart, gate, payment_mode='test', *, owner, env=None, now=None):
    """execute(party_id, cart, gate, payment_mode): cart is the owner's ZeptoCart client."""
    return await ZeptoOrderGate(cart, payment_mode, env=env).execute(owner, party_id, gate, now=now)

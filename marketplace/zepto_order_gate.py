"""Payment-mode and approval gate for Zepto order/payment tools.

Test mode (the default) cannot reach any order or payment tool: the gate fails
before credentials or HTTP are touched and only produces a dry-run receipt.
Real mode needs an explicit operator flag, is refused in CI, and every call
needs a fresh CartApproval bound to the exact live cart content hash.

CartApproval is a deliberately small interface; the W4 approval gate service
is expected to issue and record these (events / HCS) and own expiry policy.
"""
from __future__ import annotations

import enum
import os
import secrets
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from commerce.discovery.providers import ProviderError
from marketplace.zepto_cart import CONTRACT, ORDER_TOOLS, cart_hash, content_of, enabled_tools

REAL_MODE_FLAG = 'SCOUT_ZEPTO_REAL_ORDERS'
REAL_MODE_CONFIRMATION = 'i-approve-real-rupee-orders'
CI_MARKERS = ('CI', 'GITHUB_ACTIONS', 'BUILDKITE', 'GITLAB_CI', 'PYTEST_CURRENT_TEST')
PLACEMENT_TOOLS = frozenset({'get_payment_methods', 'create_order', 'create_upi_reserve_pay_order'})
STATUS_TOOLS = ORDER_TOOLS - PLACEMENT_TOOLS
APPROVAL_TTL = timedelta(minutes=10)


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


@dataclass(frozen=True)
class CartApproval:
    cart_hash: str
    subtotal_paise: int
    expires_at: datetime
    approval_id: str = field(default_factory=lambda: secrets.token_urlsafe(16))

    @classmethod
    def for_cart(cls, cart, *, ttl=APPROVAL_TTL, clock=None):
        if cart['subtotal_paise'] is None or not cart['items']:
            raise ProviderError('cart_not_approvable')
        current = (clock or (lambda: datetime.now(timezone.utc)))()
        return cls(cart_hash=cart_hash(cart), subtotal_paise=cart['subtotal_paise'], expires_at=current + ttl)


def dry_run_receipt(cart):
    """Test-mode outcome: what would be ordered. No order or payment tool is called."""
    return dict(mode=PaymentMode.TEST.value, order_placed=False, provider_id='zepto',
                items=[dict(i) for i in cart['items']], subtotal_paise=cart['subtotal_paise'],
                cart_hash=cart_hash(cart),
                notice='Dry run - order not placed. Fees and delivery charges are confirmed only by Zepto at checkout.')


class ZeptoOrderGate:
    def __init__(self, cart, requested_mode='test', *, env=None, clock=None):
        # Resolved here, never accepted pre-built, so CI checks cannot be bypassed.
        self.cart, self.mode = cart, resolve_payment_mode(requested_mode, env)
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.consumed, self.orders = set(), {}

    async def call(self, owner, name, arguments, approval):
        if name not in ORDER_TOOLS:
            raise ProviderError('unsupported_capability')
        if self.mode is not PaymentMode.REAL:
            raise ProviderError('order_tools_disabled_in_test_mode')
        if not isinstance(approval, CartApproval):
            raise ProviderError('approval_required')
        if approval.expires_at <= self.clock():
            raise ProviderError('approval_expired')
        if name in PLACEMENT_TOOLS and approval.approval_id in self.consumed:
            raise ProviderError('approval_already_used')
        if name in STATUS_TOOLS and arguments.get('orderId') not in self.orders.get(approval.approval_id, set()):
            raise ProviderError('order_not_from_this_approval')

        async def steps(session, enabled):
            if name not in enabled:
                raise ProviderError('schema_incompatible')
            if name in PLACEMENT_TOOLS:
                live = await self.cart._call(session, enabled, 'view_cart', {})
                if cart_hash(live) != approval.cart_hash or live['subtotal_paise'] != approval.subtotal_paise:
                    raise ProviderError('approval_cart_mismatch')
            from jsonschema import ValidationError, validate
            try:
                validate(arguments, CONTRACT[name]['inputSchema'])
            except ValidationError:
                raise ProviderError('invalid_provider_arguments') from None
            return content_of(await session.rpc('tools/call', {'name': name, 'arguments': arguments}))

        connection_id, session = await self.cart._session(owner)
        try:
            async with session:
                result = await steps(session, enabled_tools(await session.tools()))
        except ProviderError as error:
            if error.code == 'authentication_required':
                raise ProviderError('zepto_session_expired') from None
            raise
        if name in {'create_order', 'create_upi_reserve_pay_order'} and arguments.get('confirmOrder') is True:
            # A placed order consumes the approval. orderId field name is UNVERIFIED.
            self.consumed.add(approval.approval_id)
            if isinstance(result.get('orderId'), str):
                self.orders.setdefault(approval.approval_id, set()).add(result['orderId'])
        return result

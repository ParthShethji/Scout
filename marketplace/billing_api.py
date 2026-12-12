"""Billing routes for the signed-in user (I1): credits, credit packs and the Plus plan, plus Scout's public UCP
agent profile.

Every billing route depends on ``current_user``; no body or query carries a buyer id. The Stripe customer is the
user's own (``buyer_agents.stripe_customer_id``, created on first purchase through ``StripePaymentSetup``). The
Stripe webhook stays public and signature-verified (``marketplace.payments.webhooks``), mounted by ``api.py``.
Bodies are validated here so a bad body is never reflected; errors are ``{"detail": {"code", "message"}}``.
"""
from __future__ import annotations

import os
from typing import Annotated, Any, Callable, Literal, Optional

from fastapi import APIRouter, Body, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, StrictInt, ValidationError

from marketplace.auth import CurrentUser, current_user
from marketplace.payments import billing, topup


class CheckoutIn(BaseModel):
    model_config = ConfigDict(extra='forbid')
    pack: Literal['starter', 'pro']


class SubscribeIn(BaseModel):
    model_config = ConfigDict(extra='forbid')
    plan: Literal['plus'] = 'plus'


class TopupIn(BaseModel):
    model_config = ConfigDict(extra='forbid')
    amount_paise: Annotated[StrictInt, Field(ge=topup.MIN_TOPUP_PAISE, le=topup.MAX_TOPUP_PAISE)]


class ConfirmIn(BaseModel):
    model_config = ConfigDict(extra='forbid')
    session_id: Annotated[str, Field(pattern=r'^cs_(test_)?[A-Za-z0-9]{10,200}$')]


def _error(status: int, code: str, message: str) -> HTTPException:
    return HTTPException(status, {'code': code, 'message': message})


def _parse(model, body):
    try:
        return model.model_validate(body if body is not None else {})
    except ValidationError as exc:  # field names only, never the submitted values
        fields = sorted({'.'.join(str(p) for p in e['loc']) or 'body' for e in exc.errors()})
        raise _error(422, 'invalid_request', 'Invalid fields: ' + ', '.join(fields)) from None


def billing_router(db, client: Any = None, *, client_factory: Optional[Callable[[], Any]] = None) -> APIRouter:
    """``client`` is the Stripe sandbox client (tests pass a fake); by default it is built on first use from
    STRIPE_SECRET_KEY, which must be an sk_test_ key."""
    router = APIRouter(prefix='/api/billing', tags=['billing'])
    holder = {'client': client}

    def stripe():
        if holder['client'] is None:
            from marketplace.payments.stripe_client import stripe_client
            try:
                holder['client'] = (client_factory or stripe_client)()
            except RuntimeError:
                raise _error(503, 'billing_unavailable', 'Billing is not configured on this server') from None
        return holder['client']

    def customer(user: CurrentUser) -> str:
        """The user's own Stripe customer; created once (idempotently) if the user has none yet."""
        from marketplace.payments.billing import StripePaymentSetup
        try:
            return StripePaymentSetup(db, stripe()).ensure_customer(user.id, user.email)
        except ValueError:
            raise _error(409, 'no_buyer', 'Finish onboarding before buying credits') from None

    @router.get('/credits')
    def credits(user: CurrentUser = Depends(current_user)):
        return {'balance': billing.credit_balance(user.id, db=db), 'plan': billing.plan_for(user.id, db=db)}

    @router.post('/credits/checkout')
    def credits_checkout(body: Any = Body(default=None), user: CurrentUser = Depends(current_user)):
        data = _parse(CheckoutIn, body)
        return {'url': billing.buy_credits(customer(user), data.pack, client=stripe())}

    @router.post('/subscribe')
    def subscribe(body: Any = Body(default=None), user: CurrentUser = Depends(current_user)):
        data = _parse(SubscribeIn, body)
        try:
            return {'url': billing.subscribe(customer(user), data.plan, client=stripe())}
        except ValueError:
            raise _error(503, 'billing_unavailable', 'The Plus plan is not set up on this server') from None

    @router.post('/checkout/confirm')
    def checkout_confirm(body: Any = Body(default=None), user: CurrentUser = Depends(current_user)):
        """Back from Checkout: Stripe is asked for the session, which must be this user's; credits as the webhook."""
        from marketplace.payments.webhooks import confirm_checkout
        data = _parse(ConfirmIn, body)
        try:
            return confirm_checkout(db, stripe(), data.session_id, customer(user))
        except LookupError:
            raise _error(404, 'not_found', 'No such checkout for this account') from None
        except Exception as exc:  # Stripe refused the lookup (unknown id): same answer, no detail echoed
            if type(exc).__module__.startswith('stripe'):
                raise _error(404, 'not_found', 'No such checkout for this account') from None
            raise

    @router.get('/wallet')
    def wallet(user: CurrentUser = Depends(current_user)):
        """The signed-in user's spending balance (paise); no buyer id is read from the request."""
        with db.tx() as c:
            balance = topup.wallet_balance(c, user.id)
        return {'balance_paise': balance, 'currency': 'INR',
                'min_topup_paise': topup.MIN_TOPUP_PAISE, 'max_topup_paise': topup.MAX_TOPUP_PAISE}

    @router.post('/wallet/topup')
    def wallet_topup(body: Any = Body(default=None), user: CurrentUser = Depends(current_user)):
        data = _parse(TopupIn, body)
        return {'url': topup.create_topup(customer(user), data.amount_paise, client=stripe(), env=os.environ)}

    return router


AGENT_PROFILE_PATH = '/.well-known/ucp'


def agent_profile(env=os.environ) -> dict:
    """Scout's UCP agent profile. Shopify fetches the URL sent as ``meta["ucp-agent"].profile`` on every UCP call;
    SCOUT_AGENT_PROFILE_URL should point here after deploy. Public, static, no secrets."""
    base = (env.get('SCOUT_PUBLIC_URL') or env.get('SCOUT_APP_URL') or '').rstrip('/')
    return {'ucp': {'version': '2026-08-25',
                    'capabilities': {'dev.ucp.shopping.cart': [{'version': '2026-04-08'}]}},
            'name': 'Scout', 'kind': 'agent',
            'description': 'Shopping agent that builds guest carts for a shopper and pays only after their approval. '
                           'Scout never calls checkout tools.',
            **({'url': base} if base else {})}


def agent_profile_router(env=None) -> APIRouter:
    router = APIRouter(tags=['ucp'])

    @router.get(AGENT_PROFILE_PATH)
    def profile():
        return agent_profile(os.environ if env is None else env)

    return router

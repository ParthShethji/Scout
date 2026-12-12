"""Stripe webhook: signature-verified, replay-safe, appends stripe.<type> timeline events and grants credits."""
from __future__ import annotations

import logging
import os
from datetime import datetime, timezone

import stripe
from fastapi import APIRouter, HTTPException, Request

from marketplace.db import event
from starlette.concurrency import run_in_threadpool

from marketplace.payments.billing import CREDIT_PACKS, _insert_object, grant_credits, set_plan
from marketplace.payments.stripe_client import SCOUT_ENV
from marketplace.payments.topup import TOPUP_KIND, credit_topup, topup_problem

log = logging.getLogger(__name__)

_HANDLED_PREFIXES = ('payment_intent.', 'invoice.')
_HANDLED = ('account.updated', 'checkout.session.completed', 'checkout.session.async_payment_succeeded',
            'checkout.session.async_payment_failed', 'billing.credit_grant.created',
            'customer.subscription.updated', 'customer.subscription.deleted')


def _handled(kind: str) -> bool:
    return kind in _HANDLED or kind.startswith(_HANDLED_PREFIXES)


def _session_problem(conn, obj: dict, customer: str | None) -> str | None:
    """Why a completed Checkout Session is not ours, or None. Credits and plans need all four checks."""
    meta = obj.get('metadata') or {}
    if meta.get('scout_env') != SCOUT_ENV:
        return 'wrong scout_env'
    if not customer or meta.get('customer_id') != customer:
        return 'customer mismatch'
    if not conn.one('SELECT 1 AS x FROM buyer_agents WHERE stripe_customer_id=?', (customer,)):
        return 'unknown customer'
    if meta.get('kind') == TOPUP_KIND:
        return topup_problem(obj)  # a wallet top-up is never judged as a credit pack, whatever else it carries
    if obj.get('mode') == 'payment':
        pack = meta.get('pack')
        if pack not in CREDIT_PACKS:
            return 'unknown pack'
        if obj.get('amount_total') != CREDIT_PACKS[pack]['cents']:
            return 'amount mismatch'
    return None


def _process(db, evt: dict) -> dict:
    kind, obj = evt['type'], evt['data']['object']
    customer = obj.get('customer')
    with db.tx() as conn:
        # Marker, timeline row and grant commit together; a failure rolls the marker back so Stripe retries.
        if not _insert_object(conn, 'webhook_event', f'webhook:{evt["id"]}', evt['id'], {'type': kind}):
            return {'received': True, 'duplicate': True}
        event(conn, customer or obj.get('id') or evt['id'], f'stripe.{kind}',
              {'stripe_event_id': evt['id'], 'object_id': obj.get('id'), 'customer': customer},
              datetime.now(timezone.utc))
        if kind == 'account.updated':
            if (obj.get('metadata') or {}).get('scout_env') == SCOUT_ENV and obj.get('charges_enabled') is True:
                from marketplace.business import promote_account
                promote_account(conn, obj['id'])  # probation business -> active; nothing else is ever reactivated
        elif kind == 'checkout.session.async_payment_failed':
            log.warning('async payment failed for session %s; nothing credited', obj.get('id'))
        elif kind in ('checkout.session.completed', 'checkout.session.async_payment_succeeded'):
            problem = _session_problem(conn, obj, customer)
            if problem:
                log.warning('refused credit grant/plan for session %s: %s', obj.get('id'), problem)
            elif (obj.get('metadata') or {}).get('kind') == TOPUP_KIND:
                if obj.get('payment_status') == 'paid':  # amount_total comes from the signed event, not the client
                    buyer = conn.one('SELECT buyer_id FROM buyer_agents WHERE stripe_customer_id=?', (customer,))
                    credit_topup(conn, session_id=obj['id'], buyer_id=buyer['buyer_id'], amount_paise=obj['amount_total'])
            elif obj.get('mode') == 'payment' and obj.get('payment_status') == 'paid':
                grant_credits(conn, session_id=obj['id'], customer_id=customer, pack=obj['metadata']['pack'])
            elif obj.get('mode') == 'subscription' and obj.get('payment_status') in ('paid', 'no_payment_required'):
                set_plan(conn, customer, 'active')
        elif kind in ('customer.subscription.updated', 'customer.subscription.deleted') and customer:
            if conn.one('SELECT 1 AS x FROM buyer_agents WHERE stripe_customer_id=?', (customer,)):
                status = 'canceled' if kind.endswith('deleted') else obj.get('status') or 'incomplete'
                set_plan(conn, customer, status, obj.get('current_period_end'))
    return {'received': True}


def confirm_checkout(db, client, session_id: str, customer_id: str) -> dict:
    """Back from Checkout: ask Stripe for the session (never trust the browser) and credit through the webhook path.
    The session must belong to ``customer_id`` (else LookupError). Credits are idempotent per session id
    (``grant:``/``topup:``), so this and the real webhook never double-credit. An unpaid session writes nothing,
    not even the marker, so a later confirm or webhook still credits it."""
    session = client.v1.checkout.sessions.retrieve(session_id)
    obj = session.to_dict() if hasattr(session, 'to_dict') else dict(session)
    if obj.get('id') != session_id or obj.get('customer') != customer_id:
        raise LookupError('Checkout session not found')
    paid = obj.get('payment_status') == 'paid' or (
        obj.get('mode') == 'subscription' and obj.get('payment_status') == 'no_payment_required')
    if not paid:
        return {'confirmed': False, 'pending': True}
    _process(db, {'id': f'confirm:{session_id}', 'type': 'checkout.session.completed', 'data': {'object': obj}})
    return {'confirmed': True}


def webhook_router(db, secret: str | None = None) -> APIRouter:
    router = APIRouter()

    @router.post('/api/stripe/webhook')
    async def stripe_webhook(request: Request):
        key = secret or os.environ.get('STRIPE_WEBHOOK_SECRET')
        if not key:
            raise HTTPException(503, 'Webhook secret not configured')
        payload = await request.body()
        try:
            evt = stripe.Webhook.construct_event(payload, request.headers.get('stripe-signature', ''), key)
        except (ValueError, stripe.SignatureVerificationError):
            raise HTTPException(400, 'Invalid signature')
        if not _handled(evt['type']):
            return {'received': True, 'ignored': True}
        evt = evt.to_dict() if hasattr(evt, 'to_dict') else evt
        return await run_in_threadpool(_process, db, evt)  # blocking DB work off the event loop

    return router

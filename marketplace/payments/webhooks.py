"""Stripe webhook: signature-verified, replay-safe, appends stripe.<type> timeline events and grants credits."""
from __future__ import annotations

import logging
import os
from datetime import datetime, timezone

import stripe
from fastapi import APIRouter, HTTPException, Request

from marketplace.db import event
from marketplace.payments.billing import CREDIT_PACKS, _insert_object, grant_credits

log = logging.getLogger(__name__)

_HANDLED_PREFIXES = ('payment_intent.', 'invoice.')
_HANDLED = ('checkout.session.completed', 'billing.credit_grant.created')


def _handled(kind: str) -> bool:
    return kind in _HANDLED or kind.startswith(_HANDLED_PREFIXES)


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
        kind = evt['type']
        if not _handled(kind):
            return {'received': True, 'ignored': True}
        obj = evt['data']['object']
        obj = obj.to_dict() if hasattr(obj, 'to_dict') else obj
        customer = obj.get('customer') if hasattr(obj, 'get') else None
        with db.tx() as conn:
            # Marker, timeline row and grant commit together; a failure rolls the marker back so Stripe retries.
            if not _insert_object(conn, 'webhook_event', f'webhook:{evt["id"]}', evt['id'], {'type': kind}):
                return {'received': True, 'duplicate': True}
            event(conn, customer or obj.get('id') or evt['id'], f'stripe.{kind}',
                  {'stripe_event_id': evt['id'], 'object_id': obj.get('id'), 'customer': customer},
                  datetime.now(timezone.utc))
            if kind == 'checkout.session.completed':
                meta = obj.get('metadata') or {}
                pack = meta.get('pack')
                if obj.get('mode') == 'payment' and obj.get('payment_status') == 'paid' and pack in CREDIT_PACKS and customer:
                    grant_credits(conn, event_id=evt['id'], customer_id=customer, pack=pack)
        return {'received': True}

    return router

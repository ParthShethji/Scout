"""Usage metering, payment setup, credits and subscription (Stripe sandbox only).

Plus scope: the $9/month Plus plan includes 1,000 consumer_search events per month, then they are metered by Stripe
(the overage price is tied to the consumer_search meter only). Searches by a Plus customer spend no credits; every
other action (negotiation, alert, business_reach) spends credits as usual, and deal_closed is fee only.

Overdraft policy: record() never blocks. It writes the credit debit first (durable, idempotent by key) and only then
sends the meter event; a Stripe failure keeps the debit and logs `meter_send_failed key=...` for a resend. Callers
that gate paid actions (I1) check has_credits() first.
"""
from __future__ import annotations

import json
import logging
import os
import time
from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from marketplace.core.contracts import MeterEvent
from marketplace.payments.stripe_client import SCOUT_ENV

log = logging.getLogger(__name__)

TASK_ID = 'S4'
METER_EVENTS = ('consumer_search', 'consumer_negotiation', 'consumer_alert', 'business_reach', 'deal_closed')
# Credits debited per metered event; deal_closed is fee only (no credits).
EVENT_CREDITS = {'consumer_search': 1, 'consumer_negotiation': 5, 'consumer_alert': 1, 'business_reach': 2, 'deal_closed': 0}
CREDIT_PACKS = {'starter': {'cents': 500, 'credits': 500, 'name': 'Scout credits: Starter'},
                'pro': {'cents': 2000, 'credits': 2500, 'name': 'Scout credits: Pro'}}
PLUS_CENTS = 900
PLUS_INCLUDED_ACTIONS = 1000
PLUS_OVERAGE_LOOKUP = 'scout_plus_overage'


def _get(obj, key, default=None):
    if obj is None:
        return default
    return obj.get(key, default) if isinstance(obj, dict) else getattr(obj, key, default)


def _meta(**extra) -> dict:
    return {'scout_env': SCOUT_ENV, 'task_id': TASK_ID, **extra}


def _insert_object(conn, kind, key, object_id, payload) -> bool:
    row = conn.execute(
        'INSERT INTO stripe_objects(kind,key,object_id,payload) VALUES(?,?,?,?::jsonb) ON CONFLICT(key) DO NOTHING RETURNING key',
        (kind, key, object_id, json.dumps(payload))).fetchone()
    return row is not None


class StripeUsageMeter:
    """UsageMeter. Idempotent per idempotency_key; never blocks the user's action on a Stripe failure."""

    def __init__(self, db, client):
        self.db, self.client = db, client

    def record(self, *, stripe_customer_id: str, event: MeterEvent, idempotency_key: str, quantity: int = 1) -> None:
        if event not in METER_EVENTS:
            raise ValueError(f'Unknown meter event: {event!r}')
        try:
            with self.db.tx() as conn:
                if conn.one('SELECT 1 AS x FROM stripe_objects WHERE key=?', (f'meter:{idempotency_key}',)):
                    return
                plus = _plan(conn, stripe_customer_id) == 'plus'
            credits = EVENT_CREDITS[event] * quantity
            if event == 'consumer_search' and plus:
                credits = 0  # Plus includes 1,000 searches; Stripe meters the overage
            if credits:
                # Debit first, durably and idempotently, so a Stripe failure or a rollback never loses it.
                with self.db.durable_tx() as conn:
                    _insert_object(conn, 'credit_usage', f'usage:{idempotency_key}', idempotency_key,
                                   {'customer_id': stripe_customer_id, 'credits': credits, 'event': event})
        except Exception:
            log.exception('meter debit failed for %s (key %s); user action not blocked', event, idempotency_key)
            return
        try:
            self.client.v1.billing.meter_events.create(params={
                'event_name': event,
                'payload': {'stripe_customer_id': stripe_customer_id, 'value': str(quantity)},
                'identifier': idempotency_key,
            })
            with self.db.durable_tx() as conn:
                _insert_object(conn, 'meter_event', f'meter:{idempotency_key}', idempotency_key,
                               {'customer_id': stripe_customer_id, 'event': event, 'quantity': quantity})
        except Exception:
            log.exception('meter_send_failed key=%s event=%s; debit kept, resend with the same key', idempotency_key, event)


class StripePaymentSetup:
    """PaymentSetup (contracts) plus verify_setup."""

    def __init__(self, db, client):
        self.db, self.client = db, client

    def ensure_customer(self, buyer_id: str, email: str) -> str:
        with self.db.tx() as conn:
            buyer = conn.one('SELECT stripe_customer_id FROM buyer_agents WHERE buyer_id=?', (buyer_id,))
            if buyer is None:
                raise ValueError(f'Unknown buyer: {buyer_id}')
            if buyer['stripe_customer_id']:
                return buyer['stripe_customer_id']
            known = conn.one('SELECT object_id FROM stripe_objects WHERE key=?', (f'cus:{buyer_id}',))
            if known:
                customer_id = known['object_id']
            else:
                customer = self.client.v1.customers.create(
                    params={'email': email, 'metadata': _meta(buyer_id=buyer_id)},
                    options={'idempotency_key': f'cus:{buyer_id}'})
                customer_id = _get(customer, 'id')
                with self.db.durable_tx() as durable:
                    _insert_object(durable, 'customer', f'cus:{buyer_id}', customer_id, {'buyer_id': buyer_id})
            conn.execute('UPDATE buyer_agents SET stripe_customer_id=? WHERE buyer_id=?', (customer_id, buyer_id))
            return customer_id

    def create_setup_intent(self, customer_id: str) -> str:
        intent = self.client.v1.setup_intents.create(params={
            'customer': customer_id, 'usage': 'off_session', 'allowed_payment_method_types': ['card'], 'metadata': _meta()})
        return _get(intent, 'client_secret')

    def verify_setup(self, customer_id: str) -> bool:
        """True only with an attached card or a succeeded SetupIntent; sets the default payment method if unset."""
        pm = None
        methods = self.client.v1.payment_methods.list(params={'customer': customer_id, 'type': 'card'})
        data = _get(methods, 'data') or []
        if data:
            pm = _get(data[0], 'id')
        else:
            intents = self.client.v1.setup_intents.list(params={'customer': customer_id})
            for si in _get(intents, 'data') or []:
                if _get(si, 'status') == 'succeeded' and _get(si, 'payment_method'):
                    pm = _get(si, 'payment_method')
                    pm = pm if isinstance(pm, str) else _get(pm, 'id')
                    break
        if not pm:
            return False
        customer = self.client.v1.customers.retrieve(customer_id)
        if not _get(_get(customer, 'invoice_settings'), 'default_payment_method'):
            self.client.v1.customers.update(customer_id, params={'invoice_settings': {'default_payment_method': pm}})
        # Indian export rule: off-session charges on a foreign card need the buyer's name and address. The card form
        # collects them; keep a copy on the customer so every later charge (and card) can carry them.
        if not _get(customer, 'address'):
            billing = _get(self.client.v1.payment_methods.retrieve(pm), 'billing_details') or {}
            name, address = _get(billing, 'name'), _get(billing, 'address')
            if name and address and _get(address, 'line1'):
                address = address if isinstance(address, dict) else address.to_dict()
                self.client.v1.customers.update(customer_id, params={'name': name, 'address': address})
        return True


def _urls(env=os.environ):
    base = env.get('SCOUT_APP_URL', 'http://localhost:5173').rstrip('/')
    return f'{base}/billing?checkout=success&session_id={{CHECKOUT_SESSION_ID}}', f'{base}/billing?checkout=cancelled'


def buy_credits(customer_id: str, pack: Literal['starter', 'pro'], *, client) -> str:
    """Checkout Session URL. Credits are granted only by the verified checkout.session.completed webhook."""
    if pack not in CREDIT_PACKS:
        raise ValueError(f'Unknown credit pack: {pack!r}')
    spec = CREDIT_PACKS[pack]
    ok, cancel = _urls()
    session = client.v1.checkout.sessions.create(params={
        'mode': 'payment', 'customer': customer_id, 'success_url': ok, 'cancel_url': cancel,
        # Indian export rule: off-session charges need the customer's name and address; Checkout saves them once.
        'billing_address_collection': 'required', 'customer_update': {'name': 'auto', 'address': 'auto'},
        'line_items': [{'quantity': 1, 'price_data': {
            'currency': 'usd', 'unit_amount': spec['cents'], 'product_data': {'name': spec['name']}}}],
        'metadata': _meta(pack=pack, customer_id=customer_id),
        'payment_intent_data': {'metadata': _meta(pack=pack, customer_id=customer_id)},
    })
    return _get(session, 'url')


def subscribe(customer_id: str, plan: Literal['plus'], *, client) -> str:
    """$9/month including 1,000 agent actions, then metered (overage price from bootstrap_billing, required)."""
    if plan != 'plus':
        raise ValueError(f'Unknown plan: {plan!r}')
    ok, cancel = _urls()
    items = [{'quantity': 1, 'price_data': {
        'currency': 'usd', 'unit_amount': PLUS_CENTS, 'recurring': {'interval': 'month'},
        'product_data': {'name': 'Scout Plus'}}}]
    overage = _get(client.v1.prices.list(params={'lookup_keys': [PLUS_OVERAGE_LOOKUP]}), 'data') or []
    if not overage:
        raise ValueError('billing not bootstrapped')
    items.append({'price': _get(overage[0], 'id')})
    session = client.v1.checkout.sessions.create(params={
        'mode': 'subscription', 'customer': customer_id, 'success_url': ok, 'cancel_url': cancel,
        # Indian export rule: off-session charges need the customer's name and address; Checkout saves them once.
        'billing_address_collection': 'required', 'customer_update': {'name': 'auto', 'address': 'auto'},
        'line_items': items, 'metadata': _meta(plan=plan, customer_id=customer_id),
        'subscription_data': {'metadata': _meta(plan=plan, customer_id=customer_id)},
    })
    return _get(session, 'url')


def _resolve_customer(conn, ref: str) -> str | None:
    if ref.startswith('cus_'):
        return ref
    row = conn.one('SELECT stripe_customer_id FROM buyer_agents WHERE buyer_id=?', (ref,))
    return row['stripe_customer_id'] if row else None


def credit_balance(customer_id: str, *, db) -> int:
    """Stored grants minus metered usage, in integer credits. Accepts a customer id or a buyer id."""
    with db.tx() as conn:
        cid = _resolve_customer(conn, customer_id)
        if not cid:
            return 0
        row = conn.one(
            "SELECT COALESCE(SUM(CASE WHEN kind='credit_grant' THEN (payload->>'credits')::int "
            "WHEN kind='credit_usage' THEN -(payload->>'credits')::int ELSE 0 END),0)::int AS bal "
            "FROM stripe_objects WHERE kind IN ('credit_grant','credit_usage') AND payload->>'customer_id'=?", (cid,))
        return row['bal']


def has_credits(buyer_id: str, cost: int = 1, *, db) -> bool:
    """Overdraft gate for paid actions. record() itself never blocks."""
    return credit_balance(buyer_id, db=db) >= cost


def grant_credits(conn, *, session_id: str, customer_id: str, pack: str) -> bool:
    """Idempotent per Checkout Session id. Returns True only when a new grant was written."""
    return _insert_object(conn, 'credit_grant', f'grant:{session_id}', session_id,
                          {'customer_id': customer_id, 'credits': CREDIT_PACKS[pack]['credits'], 'pack': pack})


def set_plan(conn, customer_id: str, status: str, current_period_end: int | None = None) -> None:
    conn.execute(
        'INSERT INTO stripe_objects(kind,key,object_id,payload) VALUES(?,?,?,?::jsonb) '
        'ON CONFLICT(key) DO UPDATE SET payload=EXCLUDED.payload',
        ('plan', f'plan:{customer_id}', customer_id,
         json.dumps({'customer_id': customer_id, 'plan': 'plus', 'status': status, 'current_period_end': current_period_end})))


def _plan(conn, customer_id: str) -> str:
    row = conn.one('SELECT payload FROM stripe_objects WHERE key=?', (f'plan:{customer_id}',))
    if not row:
        return 'free'
    p = row['payload'] if isinstance(row['payload'], dict) else json.loads(row['payload'])
    end = p.get('current_period_end')
    if p.get('status') in ('active', 'trialing') and (end is None or end > time.time()):
        return 'plus'
    return 'free'


def plan_for(buyer_id: str, *, db) -> Literal['plus', 'free']:
    with db.tx() as conn:
        cid = _resolve_customer(conn, buyer_id)
        return _plan(conn, cid) if cid else 'free'


class _CheckoutBody(BaseModel):
    buyer_id: str  # Lane A: wire current_user
    pack: Literal['starter', 'pro']


class _SubscribeBody(BaseModel):
    buyer_id: str  # Lane A: wire current_user
    plan: Literal['plus'] = 'plus'


def billing_router(db, client) -> APIRouter:
    router = APIRouter(prefix='/api/billing', tags=['billing'])

    def customer_for(buyer_id: str) -> str:
        with db.tx() as conn:
            cid = _resolve_customer(conn, buyer_id)
        if not cid:
            raise HTTPException(409, 'No Stripe customer for this buyer')
        return cid

    @router.post('/credits/checkout')
    def credits_checkout(body: _CheckoutBody):
        return {'url': buy_credits(customer_for(body.buyer_id), body.pack, client=client)}

    @router.post('/subscribe')
    def subscribe_route(body: _SubscribeBody):
        return {'url': subscribe(customer_for(body.buyer_id), body.plan, client=client)}

    @router.get('/balance')
    def balance(buyer_id: str):  # Lane A: wire current_user
        return {'credits': credit_balance(buyer_id, db=db)}

    return router

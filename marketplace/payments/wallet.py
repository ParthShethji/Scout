"""Agent wallet: one direct Stripe charge per approved purchase (sandbox only)."""
from __future__ import annotations

import json
from decimal import Decimal

import stripe

from marketplace.core.contracts import AgentPayment, paise_to_cents
from marketplace.payments.stripe_client import SCOUT_ENV


def _get(obj, *path):
    for key in path:
        if obj is None:
            return None
        obj = obj.get(key) if isinstance(obj, dict) else getattr(obj, key, None)
    return obj


class StripeAgentWallet:
    def __init__(self, db, client, *, inr_per_usd: Decimal):
        self.db, self.client, self.inr_per_usd = db, client, Decimal(inr_per_usd)

    def _stored(self, conn, approval_id: str) -> AgentPayment | None:
        row = conn.one('SELECT * FROM agent_payments WHERE approval_id=?', (approval_id,))
        if row is None:
            return None
        reason = None
        if row['status'] == 'declined':
            obj = conn.one('SELECT payload FROM stripe_objects WHERE key=?', (f'decline:{approval_id}',))
            payload = obj['payload'] if obj else None
            payload = json.loads(payload) if isinstance(payload, str) else (payload or {})
            reason = payload.get('reason')
        return AgentPayment(
            payment_intent_id=row['payment_intent_id'], approval_id=approval_id, merchant=row['merchant'],
            merchant_account_id=row['merchant_account_id'], amount_cents=row['amount_cents'],
            amount_paise=row['amount_paise'], fee_cents=row['fee_cents'], status=row['status'], decline_reason=reason)

    def pay(self, *, buyer_id: str, approval_id: str, amount_paise: int, merchant: str,
            merchant_account_id: str | None, fee_bps: int, task_id: str | None = None) -> AgentPayment:
        with self.db.tx() as conn:
            existing = self._stored(conn, approval_id)
            buyer = conn.one('SELECT stripe_customer_id FROM buyer_agents WHERE buyer_id=?', (buyer_id,))
        if existing is not None:
            return existing
        customer_id = buyer['stripe_customer_id'] if buyer else None
        if not customer_id:
            raise ValueError(f'Buyer {buyer_id} has no Stripe customer')
        customer = self.client.v1.customers.retrieve(customer_id)
        payment_method = _get(customer, 'invoice_settings', 'default_payment_method')
        if not payment_method:
            raise ValueError(f'Buyer {buyer_id} has no saved payment method')
        payment_method = payment_method if isinstance(payment_method, str) else _get(payment_method, 'id')

        cents = paise_to_cents(amount_paise, self.inr_per_usd)
        fee_cents = -(-cents * fee_bps // 10000) if merchant_account_id else 0
        params = {
            'amount': cents, 'currency': 'usd', 'customer': customer_id, 'payment_method': payment_method,
            'confirm': True, 'off_session': True, 'capture_method': 'automatic',
            'metadata': {'approval_id': approval_id, 'merchant': merchant, 'task_id': task_id or '', 'scout_env': SCOUT_ENV},
        }
        if merchant_account_id:
            params['transfer_data'] = {'destination': merchant_account_id}
            params['application_fee_amount'] = fee_cents
        reason = None
        try:
            intent = self.client.v1.payment_intents.create(params=params, options={'idempotency_key': f'pay:{approval_id}'})
            pi_id, status = _get(intent, 'id'), 'succeeded'
        except stripe.CardError as e:
            reason = getattr(e, 'decline_code', None) or getattr(e, 'code', None) or 'card_declined'
            pi_id = _get(getattr(e, 'error', None), 'payment_intent', 'id') or f'declined_{approval_id}'
            status, fee_cents = 'declined', 0

        with self.db.tx() as conn:
            conn.execute(
                'INSERT INTO agent_payments(payment_intent_id,buyer_id,approval_id,task_id,merchant,merchant_account_id,'
                'amount_paise,amount_cents,fee_cents,status) VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(approval_id) DO NOTHING',
                (pi_id, buyer_id, approval_id, task_id, merchant, merchant_account_id, amount_paise, cents, fee_cents, status))
            if reason:
                conn.execute(
                    'INSERT INTO stripe_objects(kind,key,object_id,payload) VALUES(?,?,?,?::jsonb) ON CONFLICT(key) DO NOTHING',
                    ('decline', f'decline:{approval_id}', pi_id, json.dumps({'reason': reason})))
            return self._stored(conn, approval_id)

    def refund(self, payment: AgentPayment) -> AgentPayment:
        with self.db.tx() as conn:
            current = self._stored(conn, payment.approval_id)
        if current is not None and current.status == 'refunded':
            return current
        if payment.status != 'succeeded':
            raise ValueError('Only a succeeded payment can be refunded')
        params = {
            'payment_intent': payment.payment_intent_id,
            'metadata': {'approval_id': payment.approval_id, 'scout_env': SCOUT_ENV},
        }
        if payment.merchant_account_id:
            params['reverse_transfer'] = True
            params['refund_application_fee'] = True
        self.client.v1.refunds.create(params=params, options={'idempotency_key': f'refund:{payment.approval_id}'})
        with self.db.tx() as conn:
            conn.execute("UPDATE agent_payments SET status='refunded', refunded_at=now() WHERE approval_id=?",
                         (payment.approval_id,))
            return self._stored(conn, payment.approval_id)

"""Agent wallet: one direct Stripe charge per approved purchase (sandbox only).

Two payout modes (marketplace.payments.payouts): ``ledger`` (default) charges the buyer on Scout's platform account
in INR, with a description, and records the payee's share and Scout's fee as a payout row in the same transaction as
the payment row; ``connect`` is the original USD destination charge with an application fee."""
from __future__ import annotations

import json
import time
from decimal import Decimal

import stripe

from marketplace.core.contracts import AgentPayment, paise_to_cents
from marketplace.payments.payouts import (PAYEE_KINDS, charge_description, payout_mode as resolve_mode,
                                          record_payout, reverse_payout)
from marketplace.payments.stripe_client import SCOUT_ENV
from marketplace.payments.topup import wallet_balance


def _get(obj, *path):
    for key in path:
        if obj is None:
            return None
        obj = obj.get(key) if isinstance(obj, dict) else getattr(obj, key, None)
    return obj


_sleep = time.sleep


class InsufficientWalletBalance(ValueError):
    """The wallet cannot cover this payment; raised before any Stripe call. Carries a code only, never amounts."""
    code = 'insufficient_wallet_balance'

    def __init__(self):
        super().__init__(self.code)


class StripeAgentWallet:
    """One direct charge per approval. A declined approval (card decline, requires_action or another
    non-succeeded status) is final: retrying needs a new approval. A processing PI stores no payment row,
    but its id is kept under stripe_objects key pi:{approval_id} so a later pay() re-checks it, never recreates."""

    def __init__(self, db, client, *, inr_per_usd: Decimal, enforce_balance: bool = True,
                 payout_mode: str | None = None):
        # enforce_balance=False exists only for legacy test fixtures that pay without a top-up; every app
        # construction path leaves it True. payout_mode None reads SCOUT_PAYOUT_MODE (default 'ledger').
        self.db, self.client, self.inr_per_usd = db, client, Decimal(inr_per_usd)
        self.enforce_balance = enforce_balance
        self.payout_mode = resolve_mode({'SCOUT_PAYOUT_MODE': payout_mode} if payout_mode else None)

    @property
    def ledger(self) -> bool:
        return self.payout_mode == 'ledger'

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
            amount_paise=row['amount_paise'], fee_cents=row['fee_cents'], status=row['status'], decline_reason=reason,
            currency=row.get('currency') or 'usd')

    def pay(self, *, buyer_id: str, approval_id: str, amount_paise: int, merchant: str,
            merchant_account_id: str | None, fee_bps: int, task_id: str | None = None,
            payee: str | None = None, payee_kind: str | None = None, payee_name: str | None = None) -> AgentPayment:
        """``payee``/``payee_kind``/``payee_name`` name who the ledger owes (ledger mode; default: the merchant,
        as a seller). Connect mode ignores them and pays ``merchant_account_id``."""
        if amount_paise <= 0:
            raise ValueError('amount_paise must be positive')
        if not 0 <= fee_bps <= 10000:
            raise ValueError('fee_bps must be between 0 and 10000')
        if self.ledger:
            if merchant_account_id:
                raise ValueError('ledger payout mode never pays a Connect account')
            payee, payee_name = payee or merchant, payee_name or merchant
            payee_kind = payee_kind or 'seller'
            if payee_kind not in PAYEE_KINDS:
                raise ValueError('payee_kind must be store or seller')

        def check_same(stored: AgentPayment) -> AgentPayment:
            with self.db.tx() as conn:
                row = conn.one('SELECT buyer_id FROM agent_payments WHERE approval_id=?', (approval_id,))
            if stored.amount_paise != amount_paise or stored.merchant != merchant or row['buyer_id'] != buyer_id:
                raise ValueError('approval already used for a different payment')
            return stored

        with self.db.tx() as conn:
            existing = self._stored(conn, approval_id)
            buyer = conn.one('SELECT stripe_customer_id FROM buyer_agents WHERE buyer_id=?', (buyer_id,))
            pending = conn.one('SELECT object_id, payload FROM stripe_objects WHERE key=?', (f'pi:{approval_id}',))
            # A replay and a re-check of an already created PI are not new spending; only a brand new charge needs
            # the balance. Same connection and transaction as the charge's own writes (a bound wallet runs inside
            # the pay transaction holding the schema-wide lock), so two payments cannot both pass.
            if existing is None and pending is None and self.enforce_balance \
                    and amount_paise > wallet_balance(conn, buyer_id):
                raise InsufficientWalletBalance()
        if existing is not None:
            return check_same(existing)
        # A PI that already exists keeps the handling it was created with, whatever SCOUT_PAYOUT_MODE says now
        # (a processing PI re-checked after a mode switch): decided by its own currency, never by the current mode.
        ledger = self.ledger
        if pending is not None:
            created = pending['payload']
            created = json.loads(created) if isinstance(created, str) else dict(created or {})
            if 'currency' not in created:  # a pi: row from before payout modes: ask Stripe what was created
                obj = self.client.v1.payment_intents.retrieve(pending['object_id'])
                created = {'currency': (_get(obj, 'currency') or 'usd').lower(),
                           'merchant_account_id': _get(obj, 'transfer_data', 'destination')}
            ledger = created['currency'] == 'inr'
            if ledger:
                merchant_account_id = None
                payee = created.get('payee') or payee or merchant
                payee_kind = created.get('payee_kind') or payee_kind or 'seller'
                payee_name = created.get('payee_name') or payee_name or merchant
                fee_bps = int(created.get('fee_bps', fee_bps))
            else:
                merchant_account_id = created.get('merchant_account_id')
        if ledger:  # INR on the platform account: Stripe's minor unit is the paisa; the fee is a payout row
            cents, fee_cents, currency = amount_paise, 0, 'inr'
        else:
            cents, currency = paise_to_cents(amount_paise, self.inr_per_usd), 'usd'
            fee_cents = -(-cents * fee_bps // 10000) if merchant_account_id else 0

        def card_for(customer_id):
            """The customer's default card, with the customer's name and address copied onto its billing details when
            missing: Indian rules refuse a foreign card's charge (an export) without them."""
            customer = self.client.v1.customers.retrieve(customer_id)
            pm = _get(customer, 'invoice_settings', 'default_payment_method')
            if not pm:
                return customer, None
            pm = pm if isinstance(pm, str) else _get(pm, 'id')
            name, address = _get(customer, 'name'), _get(customer, 'address')
            if name and address:
                card = self.client.v1.payment_methods.retrieve(pm)
                if not _get(card, 'billing_details', 'address', 'line1'):
                    address = address if isinstance(address, dict) else address.to_dict()
                    self.client.v1.payment_methods.update(pm, params={'billing_details': {'name': name, 'address': address}})
            return customer, pm

        def settle(pi_id, retry_with=None):
            """Re-evaluate a PI from Stripe: returns (status, reason); raises while it is still processing.
            ``retry_with`` (a card id): a PI whose off-session attempt failed (requires_payment_method) is confirmed
            once more on that card, so a fixed problem can be retried; still one PI per approval, never a second charge."""
            st = _get(self.client.v1.payment_intents.retrieve(pi_id), 'status')
            if st == 'requires_payment_method' and retry_with:
                try:
                    st = _get(self.client.v1.payment_intents.confirm(
                        pi_id, params={'payment_method': retry_with, 'off_session': True}), 'status')
                except stripe.CardError:
                    st = 'requires_payment_method'
            if st == 'requires_action':
                try:
                    self.client.v1.payment_intents.cancel(pi_id)
                except stripe.StripeError:
                    # It may have succeeded or moved on meanwhile: branch on the fresh status.
                    st = _get(self.client.v1.payment_intents.retrieve(pi_id), 'status')
            if st == 'succeeded':
                return 'succeeded', None
            if st == 'processing':
                # Money may still move: store no payment row; the pi: record makes the next pay() re-check it.
                raise ValueError('payment processing, reconcile via webhook')
            return 'declined', st or 'unknown'

        reason = None
        if pending is not None:
            # A PI was already created for this approval (e.g. processing): never create a second one.
            pi_id = pending['object_id']
            customer_id = buyer['stripe_customer_id'] if buyer else None
            status, reason = settle(pi_id, retry_with=card_for(customer_id)[1] if customer_id else None)
            if status == 'declined':
                fee_cents = 0
        else:
            customer_id = buyer['stripe_customer_id'] if buyer else None
            if not customer_id:
                raise ValueError(f'Buyer {buyer_id} has no Stripe customer')
            customer, payment_method = card_for(customer_id)
            if not payment_method:
                raise ValueError(f'Buyer {buyer_id} has no saved payment method')
            params = {
                'amount': cents, 'currency': currency, 'customer': customer_id, 'payment_method': payment_method,
                'confirm': True, 'off_session': True, 'capture_method': 'automatic',
                'metadata': {'approval_id': approval_id, 'merchant': merchant, 'task_id': task_id or '', 'scout_env': SCOUT_ENV},
            }
            name, address = _get(customer, 'name'), _get(customer, 'address')
            if name and address:  # Indian export rule: a foreign card's charge must carry the buyer's name and address
                params['shipping'] = {'name': name, 'address': address if isinstance(address, dict) else address.to_dict()}
            if ledger:  # Indian rules: every charge carries a description (merchant only, no buyer data)
                params['description'] = charge_description(merchant)
                params['metadata'].update({'payee': payee, 'payee_kind': payee_kind, 'fee_bps': str(fee_bps)})
            elif merchant_account_id:
                params['transfer_data'] = {'destination': merchant_account_id}
                params['application_fee_amount'] = fee_cents
            # Window: if Stripe succeeds but a later write fails, the charge exists with no payment row. The pi: record
            # below is written first (durably, surviving a caller rollback), and a retry within 24h also replays the idempotent create (pay:{approval_id}).
            try:
                intent = self.client.v1.payment_intents.create(params=params, options={'idempotency_key': f'pay:{approval_id}'})
                pi_id = _get(intent, 'id')
                with self.db.durable_tx() as conn:
                    conn.execute(
                        'INSERT INTO stripe_objects(kind,key,object_id,payload) VALUES(?,?,?,?::jsonb) ON CONFLICT(key) DO NOTHING',
                        ('payment_intent', f'pi:{approval_id}', pi_id, json.dumps({
                            'approval_id': approval_id, 'buyer_id': buyer_id, 'amount_paise': amount_paise,
                            # how this PI was created, so a later re-check keeps its handling (see above)
                            'currency': currency, 'merchant_account_id': merchant_account_id,
                            **({'payee': payee, 'payee_kind': payee_kind, 'payee_name': payee_name,
                                'fee_bps': fee_bps} if ledger else {})})))
                # A replayed create can be stale, so always re-read the PI.
                status, reason = settle(pi_id)
                if status == 'declined':
                    fee_cents = 0
            except stripe.CardError as e:
                reason = _get(e.error, 'decline_code') or e.code or 'card_declined'
                pi_id = _get(e.error, 'payment_intent', 'id') or f'declined_{approval_id}'
                status, fee_cents = 'declined', 0
            except stripe.StripeError as e:
                if not (isinstance(e, stripe.IdempotencyError) or e.http_status == 409):
                    raise
                # Another caller holds this key in flight: wait for its stored row.
                for _ in range(3):
                    _sleep(0.5)
                    with self.db.tx() as conn:
                        existing = self._stored(conn, approval_id)
                    if existing is not None:
                        return check_same(existing)
                # No row, and Stripe says the key was used with OTHER parameters (HTTP 400, not an in-flight 409):
                # an earlier create made a PI but failed before recording it (e.g. Stripe refused the charge
                # outright). Find that PI by its approval id, record it, and retry it on the card; never a second PI.
                if not (isinstance(e, stripe.IdempotencyError) and e.http_status == 400):
                    raise ValueError('payment in progress')
                # (Stripe search is unavailable for Indian accounts: list the customer's recent PIs instead.)
                recent = _get(self.client.v1.payment_intents.list(params={'customer': customer_id, 'limit': 100}), 'data') or []
                found = next((pi for pi in recent if _get(pi, 'metadata', 'approval_id') == approval_id), None)
                if found is None or _get(found, 'amount') != cents or _get(found, 'customer') != customer_id:
                    raise ValueError('payment in progress')
                pi_id = _get(found, 'id')
                with self.db.durable_tx() as conn:
                    conn.execute(
                        'INSERT INTO stripe_objects(kind,key,object_id,payload) VALUES(?,?,?,?::jsonb) ON CONFLICT(key) DO NOTHING',
                        ('payment_intent', f'pi:{approval_id}', pi_id, json.dumps({
                            'approval_id': approval_id, 'buyer_id': buyer_id, 'amount_paise': amount_paise,
                            'currency': currency, 'merchant_account_id': merchant_account_id,
                            **({'payee': payee, 'payee_kind': payee_kind, 'payee_name': payee_name,
                                'fee_bps': fee_bps} if ledger else {})})))
                status, reason = settle(pi_id, retry_with=payment_method)
                if status == 'declined':
                    fee_cents = 0

        with self.db.tx() as conn:
            inserted = conn.execute(
                'INSERT INTO agent_payments(payment_intent_id,buyer_id,approval_id,task_id,merchant,merchant_account_id,'
                'amount_paise,amount_cents,fee_cents,status,currency) VALUES(?,?,?,?,?,?,?,?,?,?,?) '
                'ON CONFLICT(approval_id) DO NOTHING',
                (pi_id, buyer_id, approval_id, task_id, merchant, merchant_account_id, amount_paise, cents, fee_cents,
                 status, currency)).rowcount == 1
            if inserted and ledger and status == 'succeeded':  # same transaction as the payment row
                record_payout(conn, approval_id=approval_id, task_id=task_id, payment_intent_id=pi_id, payee=payee,
                              payee_kind=payee_kind, payee_name=payee_name, gross_paise=amount_paise, fee_bps=fee_bps)
            if reason:
                conn.execute(
                    'INSERT INTO stripe_objects(kind,key,object_id,payload) VALUES(?,?,?,?::jsonb) ON CONFLICT(key) DO NOTHING',
                    ('decline', f'decline:{approval_id}', pi_id, json.dumps({'reason': reason})))
            return self._stored(conn, approval_id)

    def refund(self, payment: AgentPayment) -> AgentPayment:
        with self.db.tx() as conn:
            stored = self._stored(conn, payment.approval_id)
        if stored is None:
            raise ValueError('No stored payment for this approval')
        if stored.status == 'refunded':
            return stored
        if stored.status != 'succeeded':
            raise ValueError('Only a succeeded payment can be refunded')
        params = {
            'payment_intent': stored.payment_intent_id,
            'metadata': {'approval_id': stored.approval_id, 'scout_env': SCOUT_ENV},
        }
        # Decided by the stored row, not the current mode. Deliberate exception to "ledger mode never calls
        # reverse_transfer": a Connect-era payment (USD, with a destination) really transferred funds, so its refund
        # must reverse the transfer and the fee even when the app now runs in ledger mode; otherwise the buyer is
        # refunded from Scout's balance while the seller keeps the money. Ledger rows (inr, no destination) never
        # take this branch. Covered by test_connect_era_refund_in_ledger_mode_still_reverses_the_transfer.
        if stored.merchant_account_id and stored.currency != 'inr':
            params['reverse_transfer'] = True
            params['refund_application_fee'] = True
        self.client.v1.refunds.create(params=params, options={'idempotency_key': f'refund:{stored.approval_id}'})
        with self.db.tx() as conn:
            conn.execute("UPDATE agent_payments SET status='refunded', refunded_at=now() WHERE approval_id=?",
                         (stored.approval_id,))
            reverse_payout(conn, stored.approval_id)  # a plain platform refund: the payout row becomes 'reversed'
            return self._stored(conn, stored.approval_id)

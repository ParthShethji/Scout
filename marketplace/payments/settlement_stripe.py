"""Stripe settlement (sandbox only) and the store stand-in payees.

Scout charges directly, so the Settlement protocol maps onto Stripe like this:
  hold     charges the buyer now through the wallet (the name is kept for compatibility with the deal flow); a
           decline raises ValueError and nothing is recorded. Ledger payout mode (default): a platform charge whose
           payout row names the seller's agent_id (no Connect account). Connect mode: a destination charge to the
           seller's Connect account.
  release  moves no money: it records delivery. It needs a prior hold and returns the paid (RELEASED) status.
  refund   calls wallet.refund (ledger: a plain refund that marks the payout row reversed; connect: reverses the
           transfer and the fee); allowed only after hold, before release.
  status   NONE / HELD / RELEASED / REFUNDED, from the stored hold record and the stored payment row.
Stripe calls run while the deal transaction holds the schema-wide advisory lock (accepted for the demo). The
pi:/acct:/payee: records in stripe_objects are written durably (Database.durable_tx), so a rolled-back deal
transaction never causes a second charge or account; payment rows and agents.stripe_account_id stay in the deal tx.
Each deal pays under approval_id ``deal:{deal_id}``, so retries never charge twice.
"""
from __future__ import annotations

import copy
import json
from contextlib import contextmanager
from typing import Literal

from marketplace.core.contracts import AgentPayment
from marketplace.db import dumps, event, loads
from marketplace.payments.connect import ensure_connected_account
from marketplace.payments.stripe_client import SCOUT_ENV

Provider = Literal['zepto', 'instamart', 'shopify']
PAYEE_NAMES = {
    'zepto': 'Zepto (sandbox stand-in)',
    'instamart': 'Instamart (sandbox stand-in)',
    'shopify': 'Shopify stores (sandbox stand-in)',
}


def _account_id(account):
    return account['id'] if isinstance(account, dict) else account.id


def store_payee(provider: Provider, *, db, client) -> str:
    """Connect account id of the store's sandbox stand-in; created once, then read from stripe_objects."""
    if provider not in PAYEE_NAMES:
        raise ValueError(f'Unknown store provider: {provider!r}')
    key = f'payee:{provider}'
    with db.tx() as conn:
        row = conn.one('SELECT object_id FROM stripe_objects WHERE key=?', (key,))
        if row:
            return row['object_id']
        account = client.v1.accounts.create(
            params={
                'type': 'express',
                'country': 'US',
                'capabilities': {'card_payments': {'requested': True}, 'transfers': {'requested': True}},
                'business_type': 'company',
                'business_profile': {'name': PAYEE_NAMES[provider]},
                'metadata': {'stand_in': 'true', 'provider': provider, 'scout_env': SCOUT_ENV, 'task_id': 'S3'},
            },
            options={'idempotency_key': key},
        )
        account_id = _account_id(account)
        with db.durable_tx() as durable:
            durable.execute(
                'INSERT INTO stripe_objects(kind,key,object_id,payload) VALUES(?,?,?,?::jsonb) ON CONFLICT(key) DO NOTHING',
                ('payee', key, account_id, json.dumps({'provider': provider, 'stand_in': True, 'scout_env': SCOUT_ENV})))
        return account_id


def seed_payees(db, client, *, payout_mode: str | None = None) -> dict[str, str]:
    """Connect mode only: the stand-in accounts. Ledger mode needs no Stripe account, so it creates none ({})."""
    from marketplace.payments.payouts import payout_mode as resolve
    if resolve({'SCOUT_PAYOUT_MODE': payout_mode} if payout_mode else None) == 'ledger':
        return {}
    return {provider: store_payee(provider, db=db, client=client) for provider in PAYEE_NAMES}


class _BoundDb:
    """Database stand-in whose tx() yields the caller's open connection. Database.tx() takes a schema-wide
    advisory lock, so a wallet call opening its own transaction inside the deal transaction would deadlock."""

    def __init__(self, conn, db=None):
        self.conn, self.real_db = conn, db

    @contextmanager
    def tx(self):
        yield self.conn

    @contextmanager
    def durable_tx(self):
        with self.real_db.durable_tx() as conn:  # never the bound connection: must survive its rollback
            yield conn


class StripeSettlement:
    """Settlement protocol over direct Stripe charges (see the module docstring for the mapping)."""

    def __init__(self, db, wallet, *, fee_bps: int = 500):
        self.db, self.wallet, self.fee_bps = db, wallet, fee_bps

    @staticmethod
    def _approval(deal_id: str) -> str:
        return f'deal:{deal_id}'

    def _op(self, c, deal_id, operation):
        return c.one('SELECT * FROM settlement_operations WHERE deal_id=? AND operation=?', (deal_id, operation))

    def _wallet(self, c):
        """A copy of the wallet that reads and writes inside the deal transaction `c` (never a second one)."""
        bound = copy.copy(self.wallet)
        bound.db = _BoundDb(c, self.db)
        return bound

    def _payment(self, c, deal_id: str) -> AgentPayment | None:
        row = c.one('SELECT * FROM agent_payments WHERE approval_id=?', (self._approval(deal_id),))
        if row is None:
            return None
        return AgentPayment(
            payment_intent_id=row['payment_intent_id'], approval_id=row['approval_id'], merchant=row['merchant'],
            merchant_account_id=row['merchant_account_id'], amount_cents=row['amount_cents'],
            amount_paise=row['amount_paise'], fee_cents=row['fee_cents'], status=row['status'],
            currency=row.get('currency') or 'usd')

    def status(self, c, deal_id):
        if self._op(c, deal_id, 'hold') is None:
            return 'NONE'
        payment = self._payment(c, deal_id)
        if payment is not None and payment.status == 'refunded':
            return 'REFUNDED'
        return 'RELEASED' if self._op(c, deal_id, 'release') else 'HELD'

    def _record(self, c, deal, operation, status, now, extra=None):
        result = {'deal_id': deal['deal_id'], 'status': status, 'amount': deal['amount'], 'currency': deal['currency'],
                  'rail': deal['rail'], 'adapter': 'StripeSettlement', 'test_mode': True, **(extra or {})}
        c.execute('INSERT INTO settlement_operations VALUES (?,?,?,?,?)',
                  (deal['deal_id'], operation, deal['amount'], dumps(result), now.isoformat()))
        event(c, deal['deal_id'], 'settlement.' + operation, result, now)
        return result

    def hold(self, c, deal, now):
        existing = self._op(c, deal['deal_id'], 'hold')
        if existing:
            if existing['amount'] != deal['amount']:
                raise ValueError('Idempotency conflict')
            return loads(existing['result'])
        row = c.one('SELECT n.buyer_id, a.agent_id, a.name FROM needs n, listings l, agents a '
                    'WHERE n.need_id=? AND l.listing_id=? AND a.agent_id=l.agent_id', (deal['need_id'], deal['listing_id']))
        if row is None:
            raise ValueError('Deal has no buyer or seller')
        if getattr(self.wallet, 'payout_mode', 'connect') == 'ledger':  # no Connect account: the ledger names the seller
            account_id, payee = None, {'payee': row['agent_id'], 'payee_kind': 'seller', 'payee_name': row['name']}
        else:
            account_id = ensure_connected_account(_BoundDb(c, self.db), row['agent_id'], client=self.wallet.client)
            payee = {}
        payment = self._wallet(c).pay(
            buyer_id=row['buyer_id'], approval_id=self._approval(deal['deal_id']), amount_paise=int(deal['amount']),
            merchant=row['name'], merchant_account_id=account_id, fee_bps=self.fee_bps, task_id=deal['deal_id'],
            **payee)
        if payment.status != 'succeeded':
            raise ValueError(f'Payment declined: {payment.decline_reason or payment.status}')
        return self._record(c, deal, 'hold', 'HELD', now, {
            'payment_intent_id': payment.payment_intent_id, 'amount_cents': payment.amount_cents,
            'fee_cents': payment.fee_cents, 'charge_currency': payment.currency})

    def release(self, c, deal, now):
        existing = self._op(c, deal['deal_id'], 'release')
        if existing:
            return loads(existing['result'])
        if self.status(c, deal['deal_id']) != 'HELD':
            raise ValueError('Conflicting settlement operation')
        ledger = getattr(self.wallet, 'payout_mode', 'connect') == 'ledger'
        return self._record(c, deal, 'release', 'RELEASED', now, {'payout': 'pending'} if ledger else None)

    def refund(self, c, deal, now):
        existing = self._op(c, deal['deal_id'], 'refund')
        if existing:
            return loads(existing['result'])
        if self.status(c, deal['deal_id']) != 'HELD':
            raise ValueError('Conflicting settlement operation')
        payment = self._payment(c, deal['deal_id'])
        refunded = self._wallet(c).refund(payment)
        return self._record(c, deal, 'refund', 'REFUNDED', now, {'payment_intent_id': refunded.payment_intent_id})

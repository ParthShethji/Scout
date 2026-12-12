"""Wallet top-ups (L1): the agent's spending balance, funded through Stripe Checkout (sandbox only).

Ledger, in integer paise, with no second table:
  topup.completed    a ``stripe_objects`` row (kind ``wallet_topup``, key ``topup:{session_id}``). Written only by the
                     verified ``checkout.session.completed`` webhook (``credit_topup``); never on the redirect.
  payment.succeeded  an ``agent_payments`` row with status ``succeeded`` (the debit), written by ``StripeAgentWallet.pay``.
  payment.refunded   the same row after ``refund`` flips it to ``refunded`` (it stops counting as a debit).
``wallet_balance`` = topups - succeeded payments. A declined payment is stored as ``declined`` and never debits.

Credit packs (usage credits, USD) and wallet top-ups (spending money, INR) are separate: a pack session never credits
the wallet and a top-up session never grants credits.
"""
from __future__ import annotations

import os

from marketplace.payments.billing import _get, _insert_object
from marketplace.payments.stripe_client import SCOUT_ENV

TOPUP_KIND = 'wallet_topup'
TOPUP_TASK_ID = 'wallet-topup'
MIN_TOPUP_PAISE = 10_000  # Rs 100
MAX_TOPUP_PAISE = 1_000_000  # Rs 10,000


def _is_paise(value) -> bool:
    return type(value) is int and MIN_TOPUP_PAISE <= value <= MAX_TOPUP_PAISE


def _urls(env) -> tuple[str, str]:
    """Return URLs come from configuration (like the business onboarding links), never from a request Host header."""
    base = (env.get('SCOUT_PUBLIC_URL') or 'http://localhost:5173').rstrip('/')
    return f'{base}/#/wallet?topup=success&session_id={{CHECKOUT_SESSION_ID}}', f'{base}/#/wallet?topup=cancelled'


def create_topup(customer_id: str, amount_paise: int, *, client, env=os.environ) -> str:
    """Checkout Session URL (mode payment, INR). The wallet is credited only by the verified webhook."""
    if not _is_paise(amount_paise):
        raise ValueError(f'Top-up must be a whole number of paise between {MIN_TOPUP_PAISE} and {MAX_TOPUP_PAISE}')
    ok, cancel = _urls(env)
    meta = {'kind': TOPUP_KIND, 'scout_env': SCOUT_ENV, 'customer_id': customer_id, 'task_id': TOPUP_TASK_ID}
    session = client.v1.checkout.sessions.create(params={
        'mode': 'payment', 'allowed_payment_method_types': ['card'], 'customer': customer_id, 'success_url': ok, 'cancel_url': cancel,
        # Indian export rule: off-session charges need the customer's name and address; Checkout saves them once.
        'billing_address_collection': 'required', 'customer_update': {'name': 'auto', 'address': 'auto'},
        'line_items': [{'quantity': 1, 'price_data': {
            'currency': 'inr', 'unit_amount': amount_paise, 'product_data': {'name': 'Scout wallet top-up'}}}],
        'metadata': dict(meta),
        'payment_intent_data': {'metadata': dict(meta), 'description': 'Scout wallet top-up'},  # Indian rules: charges carry a description
    })
    return _get(session, 'url')


def topup_problem(obj: dict) -> str | None:
    """Why a completed top-up session must not credit the wallet (beyond the ownership checks), or None."""
    if obj.get('mode') != 'payment':
        return 'not a payment session'
    if str(obj.get('currency') or '').lower() != 'inr':
        return 'wrong currency'
    if not _is_paise(obj.get('amount_total')):
        return 'amount out of bounds'
    return None


def credit_topup(conn, *, session_id: str, buyer_id: str, amount_paise: int) -> bool:
    """Idempotent per Checkout Session id (``topup:{session_id}``). True only when a new credit was written."""
    return _insert_object(conn, TOPUP_KIND, f'topup:{session_id}', session_id,
                          {'buyer_id': buyer_id, 'amount_paise': int(amount_paise)})


def wallet_balance(conn, buyer_id: str) -> int:
    """Paise available to spend. Reads on the caller's connection, so a payment made in the same transaction
    sees every earlier credit and debit of that transaction."""
    topups = conn.one(
        "SELECT COALESCE(SUM((payload->>'amount_paise')::bigint),0)::bigint AS n FROM stripe_objects "
        "WHERE kind=? AND payload->>'buyer_id'=?", (TOPUP_KIND, buyer_id))['n']
    spent = conn.one(
        "SELECT COALESCE(SUM(amount_paise),0)::bigint AS n FROM agent_payments WHERE buyer_id=? AND status='succeeded'",
        (buyer_id,))['n']
    # A created PaymentIntent with no payment row yet (processing) may still succeed: hold its amount until the row
    # exists (succeeded debits, declined/refunded stop counting). Its own re-check skips the balance check.
    held = conn.one(
        "SELECT COALESCE(SUM((o.payload->>'amount_paise')::bigint),0)::bigint AS n FROM stripe_objects o "
        "WHERE o.kind='payment_intent' AND left(o.key,3)='pi:' "
        "AND o.payload->>'amount_paise' IS NOT NULL AND o.payload->>'buyer_id'=? "
        "AND NOT EXISTS (SELECT 1 FROM agent_payments p WHERE p.approval_id=o.payload->>'approval_id')",
        (buyer_id,))['n']
    return int(topups) - int(spent) - int(held)

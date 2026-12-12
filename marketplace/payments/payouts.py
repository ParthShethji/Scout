"""Payout mode and the split ledger (P1).

``SCOUT_PAYOUT_MODE`` selects how a payee is paid:
  ledger   (default) Scout charges the buyer on its own platform account, in INR, and records each payee's share
           and Scout's fee here. No Connect account, transfer or application fee is ever used. Payouts show as
           pending: no money reaches a payee until bank payouts exist.
  connect  the original path: destination charges with an application fee to a Connect account. Kept intact for a
           future platform account that can onboard sellers (the hackathon sandbox is an India account, where
           seller accounts can never receive ``transfers``).

Ledger rows: one ``stripe_objects`` row per succeeded charge, kind ``payout``, key ``payout:{approval_id}``, payload
``{payee, payee_kind, payee_name, gross_paise, fee_paise, net_paise, status, approval_id, task_id}`` with
``fee_paise = ceil(gross * fee_bps / 10000)`` and ``net = gross - fee`` (integer paise). It is written in the same
transaction as the ``agent_payments`` row; a refund flips ``status`` to ``reversed`` (never a second row).
Payout data never reaches a model.
"""
from __future__ import annotations

import json
import os

PAYOUT_KIND = 'payout'
MODES = ('ledger', 'connect')
PAYEE_KINDS = ('store', 'seller')
DESCRIPTION_MAX = 200
LEDGER_MESSAGE = 'Scout collects payment and records your earnings. Bank payouts are coming soon.'


def payout_mode(env=None) -> str:
    env = os.environ if env is None else env
    mode = (env.get('SCOUT_PAYOUT_MODE') or 'ledger').strip().lower() or 'ledger'
    if mode not in MODES:
        raise ValueError(f'Unknown SCOUT_PAYOUT_MODE {mode!r}: use ledger or connect')
    return mode


def split(gross_paise: int, fee_bps: int) -> tuple[int, int]:
    """(fee_paise, net_paise): the fee rounds up to a whole paisa, the payee gets the rest."""
    if type(gross_paise) is not int or gross_paise < 0:
        raise ValueError('gross_paise must be a non-negative integer')
    if type(fee_bps) is not int or not 0 <= fee_bps <= 10000:
        raise ValueError('fee_bps must be between 0 and 10000')
    fee = -(-gross_paise * fee_bps // 10000)
    return fee, gross_paise - fee


def charge_description(merchant: str) -> str:
    """Required on every Indian charge. Names the merchant only: no buyer data and no amounts."""
    name = ' '.join(str(merchant or 'a merchant').split())
    return f'Scout purchase from {name}'[:DESCRIPTION_MAX]


def record_payout(conn, *, approval_id: str, task_id: str | None, payment_intent_id: str, payee: str,
                  payee_kind: str, payee_name: str, gross_paise: int, fee_bps: int) -> bool:
    """Idempotent per approval. True only when a new row was written."""
    if payee_kind not in PAYEE_KINDS:
        raise ValueError('payee_kind must be store or seller')
    fee, net = split(gross_paise, fee_bps)
    payload = {'payee': payee, 'payee_kind': payee_kind, 'payee_name': payee_name, 'gross_paise': gross_paise,
               'fee_paise': fee, 'net_paise': net, 'status': 'pending', 'approval_id': approval_id,
               'task_id': task_id or ''}
    cur = conn.execute(
        'INSERT INTO stripe_objects(kind,key,object_id,payload) VALUES(?,?,?,?::jsonb) ON CONFLICT(key) DO NOTHING',
        (PAYOUT_KIND, f'payout:{approval_id}', payment_intent_id, json.dumps(payload)))
    return cur.rowcount == 1


def reverse_payout(conn, approval_id: str) -> bool:
    """pending -> reversed, in place. True only when the row changed."""
    cur = conn.execute(
        "UPDATE stripe_objects SET payload = jsonb_set(payload, '{status}', '\"reversed\"') "
        "WHERE kind=? AND key=? AND payload->>'status' <> 'reversed'", (PAYOUT_KIND, f'payout:{approval_id}'))
    return cur.rowcount == 1


def _payload(row) -> dict:
    payload = row['payload']
    return json.loads(payload) if isinstance(payload, str) else dict(payload or {})


def payout_for(conn, approval_id: str) -> dict | None:
    row = conn.one('SELECT payload FROM stripe_objects WHERE kind=? AND key=?', (PAYOUT_KIND, f'payout:{approval_id}'))
    return _payload(row) if row else None


def payee_payouts(conn, payee: str, payee_kind: str) -> list[dict]:
    """A payee's own rows, newest first: amounts, status and date only (no buyer, approval, task or PI)."""
    rows = conn.all("SELECT payload, created_at FROM stripe_objects WHERE kind=? AND payload->>'payee'=? "
                    "AND payload->>'payee_kind'=? ORDER BY created_at DESC, key", (PAYOUT_KIND, payee, payee_kind))
    out = []
    for row in rows:
        p = _payload(row)
        created = row['created_at']
        out.append({'gross_paise': int(p['gross_paise']), 'fee_paise': int(p['fee_paise']),
                    'net_paise': int(p['net_paise']), 'status': p['status'],
                    'date': created.isoformat() if hasattr(created, 'isoformat') else str(created)})
    return out

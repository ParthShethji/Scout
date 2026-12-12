"""Connect Express test accounts for sellers (sandbox only)."""
from __future__ import annotations

import json

from marketplace.payments.stripe_client import SCOUT_ENV


def ensure_connected_account(db, seller_id: str, *, client, task_id: str | None = None) -> str:
    with db.tx() as conn:
        agent = conn.one('SELECT name, stripe_account_id FROM agents WHERE agent_id=?', (seller_id,))
        if agent is None:
            raise ValueError(f'Unknown seller: {seller_id}')
        if agent['stripe_account_id']:
            return agent['stripe_account_id']
        # The durable acct: row outlives a rolled-back caller transaction: reuse it, never create a second account.
        known = conn.one('SELECT object_id FROM stripe_objects WHERE key=?', (f'acct:{seller_id}',))
        if known:
            conn.execute('UPDATE agents SET stripe_account_id=? WHERE agent_id=?', (known['object_id'], seller_id))
            return known['object_id']
        account = client.v1.accounts.create(
            params={
                'type': 'express',
                'country': 'US',
                'capabilities': {'card_payments': {'requested': True}, 'transfers': {'requested': True}},
                'business_type': 'company',
                'business_profile': {'name': agent['name']},
                'metadata': {'seller_id': seller_id, 'scout_env': SCOUT_ENV, **({'task_id': task_id} if task_id else {})},
            },
            options={'idempotency_key': f'acct:{seller_id}'},
        )
        account_id = account['id'] if isinstance(account, dict) else account.id
        with db.durable_tx() as durable:
            durable.execute(
                'INSERT INTO stripe_objects(kind,key,object_id,payload) VALUES(?,?,?,?::jsonb) ON CONFLICT(key) DO NOTHING',
                ('account', f'acct:{seller_id}', account_id, json.dumps({'seller_id': seller_id, 'scout_env': SCOUT_ENV})),
            )
        conn.execute('UPDATE agents SET stripe_account_id=? WHERE agent_id=?', (account_id, seller_id))
        return account_id

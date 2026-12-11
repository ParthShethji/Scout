"""Connect Express test accounts for sellers (sandbox only)."""
from __future__ import annotations

import json

from marketplace.payments.stripe_client import SCOUT_ENV


def ensure_connected_account(db, seller_id: str, *, client) -> str:
    with db.tx() as conn:
        agent = conn.one('SELECT name, stripe_account_id FROM agents WHERE agent_id=?', (seller_id,))
        if agent is None:
            raise ValueError(f'Unknown seller: {seller_id}')
        if agent['stripe_account_id']:
            return agent['stripe_account_id']
        account = client.v1.accounts.create(
            params={
                'type': 'express',
                'country': 'US',
                'capabilities': {'card_payments': {'requested': True}, 'transfers': {'requested': True}},
                'business_type': 'company',
                'business_profile': {'name': agent['name']},
                'metadata': {'seller_id': seller_id, 'scout_env': SCOUT_ENV},
            },
            options={'idempotency_key': f'acct:{seller_id}'},
        )
        account_id = account['id'] if isinstance(account, dict) else account.id
        conn.execute('UPDATE agents SET stripe_account_id=? WHERE agent_id=?', (account_id, seller_id))
        conn.execute(
            'INSERT INTO stripe_objects(kind,key,object_id,payload) VALUES(?,?,?,?::jsonb) ON CONFLICT(key) DO NOTHING',
            ('account', f'acct:{seller_id}', account_id, json.dumps({'seller_id': seller_id, 'scout_env': SCOUT_ENV})),
        )
        return account_id

"""Atomic owner-scoped aggregates. No model/provider calls inside mutations."""
from __future__ import annotations

from copy import deepcopy
from threading import RLock

from commerce.discovery.contracts import identity, now


def empty_basket(owner):
    return dict(schema_version=1, basket_id=identity(), owner_id=owner, revision=0,
                created_at=now().isoformat(), updated_at=now().isoformat(),
                budget_paise=None, lines={}, operations={}, handoffs={}, commands={}, events=[])


class MemoryBasketRepository:
    """Test/demo repository; never selected implicitly by the production API."""
    def __init__(self):
        self._baskets = {}
        self._lock = RLock()

    def mutate(self, owner, action):
        with self._lock:
            basket = deepcopy(self._baskets.get(owner) or empty_basket(owner))
            result = action(basket)
            self._baskets[owner] = basket
            return deepcopy(result)

    def read(self, owner):
        return self.mutate(owner, lambda b: b)

    def pending_owners(self):
        with self._lock:
            return [owner for owner, basket in self._baskets.items()
                    if any(op['status'] in {'queued', 'running'} for op in basket['operations'].values())]

    def connection_owner(self, state_hash, provider_id='zepto'):
        with self._lock:
            return next((owner for owner, basket in self._baskets.items()
                if basket.get('provider_connections', {}).get(provider_id, {}).get('state_hash') == state_hash), None)


class PostgresBasketRepository:
    def __init__(self, db):
        self.db = db

    def mutate(self, owner, action):
        from marketplace.db import dumps, loads
        # Separate from Database.tx: settlement retains its schema-wide lock.
        with self.db.connect() as connection:
            connection.execute('INSERT INTO baskets(owner_id, basket_id, state) VALUES (%s,%s,%s::jsonb) '
                'ON CONFLICT(owner_id) DO NOTHING', (owner, identity(), dumps(empty_basket(owner))))
            row = connection.execute('SELECT basket_id,state FROM baskets WHERE owner_id=%s FOR UPDATE', (owner,)).fetchone()
            basket = loads(row['state'])
            basket['basket_id'] = row['basket_id']
            previous_events = len(basket['events'])
            result = deepcopy(action(basket))
            connection.execute('UPDATE baskets SET state=%s::jsonb, revision=%s, updated_at=now() WHERE owner_id=%s',
                               (dumps(basket), basket['revision'], owner))
            for event in basket['events'][previous_events:]:
                connection.execute('INSERT INTO basket_events(basket_id,sequence,kind,payload) VALUES (%s,%s,%s,%s::jsonb)',
                    (basket['basket_id'], event['sequence'], event['kind'], dumps(event)))
            return result

    def read(self, owner):
        return self.mutate(owner, lambda b: b)

    def pending_owners(self):
        with self.db.connect() as connection:
            rows = connection.execute("SELECT owner_id FROM baskets WHERE EXISTS (SELECT 1 FROM "
                "jsonb_each(state->'operations') AS op WHERE op.value->>'status' IN ('queued','running')) LIMIT 100").fetchall()
            return [r['owner_id'] for r in rows]

    def connection_owner(self, state_hash, provider_id='zepto'):
        with self.db.connect() as connection:
            row = connection.execute("SELECT owner_id FROM baskets WHERE state->'provider_connections'->%s->>'state_hash'=%s",
                                     (provider_id, state_hash)).fetchone()
            return row['owner_id'] if row else None

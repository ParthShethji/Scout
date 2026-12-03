"""Onboarding step 3: delivery status read from the real provider connection store.

An onboarding buyer only sees provider connections through an explicit, stored
link to a basket owner, created by that owner's authenticated basket credential.
Nothing is inferred from names or IDs. Without a link the status is ``not_linked``.
Only opaque saved-address references are stored, never address text.
"""
from __future__ import annotations

from typing import Callable, Optional

from marketplace.db import loads

PROVIDERS = ('zepto', 'instamart')
CONNECTED = frozenset({'connected_unreviewed', 'reviewed'})

ConnectionReader = Callable[[str], dict]


class PostgresConnectionReader:
    """Read-only view of ``baskets.state.provider_connections``; never creates a basket row."""

    def __init__(self, db):
        self.db = db

    def __call__(self, owner: str) -> dict:
        with self.db.connect() as raw:
            row = raw.execute("SELECT state->'provider_connections' AS pc FROM baskets WHERE owner_id=%s",
                              (owner,)).fetchone()
        value = loads(row['pc']) if row and row['pc'] else {}
        return value if isinstance(value, dict) else {}


def _row(connections: dict, provider: str) -> dict:
    row = (connections or {}).get(provider)
    return row if isinstance(row, dict) else {}


def saved_address_id(row: dict) -> Optional[str]:
    delivery = row.get('delivery')
    return delivery.get('address_id') if isinstance(delivery, dict) else None


def validated_refs(refs: dict[str, Optional[str]], connections: dict) -> dict:
    """Checks each requested ref against the address stored on that provider connection.

    The basket stores only the address the owner chose through the provider's own
    address list (``choose_address`` validates it against the live list), so that
    is the list we can check here. Errors never echo the submitted reference.
    """
    stored = {}
    for provider in PROVIDERS:
        ref = refs.get(f'{provider}_address_ref')
        stored[f'{provider}_address_ref'] = ref
        stored[f'{provider}_connection_id'] = None
        if ref is None:
            continue
        row = _row(connections, provider)
        if row.get('status') not in CONNECTED:
            raise ValueError(f'Connect {provider} in the basket before choosing a saved address')
        if saved_address_id(row) is None:
            raise ValueError(f'Choose a saved {provider} address in the basket first')
        if saved_address_id(row) != ref:
            raise ValueError(f'That reference is not the saved address on the linked {provider} connection')
        stored[f'{provider}_connection_id'] = row.get('connection_id')
    return stored


def delivery_status(link: Optional[dict], connections: Optional[dict], stored: Optional[dict] = None) -> dict:
    """Public-safe live status: connection state and whether stored refs still match. No address text."""
    if not link:
        return {'state': 'not_linked', 'linked': False,
                'providers': {p: {'state': 'not_linked', 'connected': False, 'address_selected': False,
                                  'address_ref_current': False} for p in PROVIDERS}}
    stored = stored or {}
    providers = {}
    for provider in PROVIDERS:
        row = _row(connections, provider)
        state = row.get('status') or 'disconnected'
        ref = stored.get(f'{provider}_address_ref')
        current = bool(ref) and state in CONNECTED and saved_address_id(row) == ref \
            and row.get('connection_id') == stored.get(f'{provider}_connection_id')
        providers[provider] = {'state': state, 'connected': state in CONNECTED,
                               'address_selected': saved_address_id(row) is not None, 'address_ref_current': current}
    return {'state': 'linked', 'linked': True, 'linked_at': link.get('linked_at'), 'providers': providers}

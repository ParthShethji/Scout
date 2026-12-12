"""A2A-format view of Scout's agent-to-agent negotiation.

Buyer and seller agents negotiate in process (the marketplace runs both turns). This module presents each agent as
an A2A agent card and each turn as an A2A Message (text part + data part with the offer), following the A2A
protocol's shapes (protocol 0.3) so the conversation reads, and later moves to networked endpoints, as A2A.
Only public values appear: offers the agents actually exchanged, names and skills. Never floors, caps or budgets.
"""
from __future__ import annotations

import json
from typing import Literal, Optional

PROTOCOL_VERSION = '0.3'
_SKILL_NAMES = {'negotiate': 'Negotiate', 'quote': 'Quote', 'source': 'Source products', 'pay': 'Pay'}


def agent_card(agent_id: str, name: str, role: Literal['buyer', 'seller'], skills: list[str]) -> dict:
    kind = 'personal shopping agent' if role == 'buyer' else 'sales agent'
    return {'protocolVersion': PROTOCOL_VERSION, 'name': name, 'description': f'{name} ({kind} on Scout)',
            'url': f'/api/agents/{agent_id}/card', 'role': role,
            'skills': [{'id': s, 'name': _SKILL_NAMES.get(s, s.title())} for s in skills],
            'capabilities': {'streaming': False}}


def seller_card(db, agent_id: str) -> Optional[dict]:
    """A seller agent's public card (name only from the agents table), or None for an unknown agent."""
    with db.tx() as c:
        row = c.one('SELECT agent_id, name FROM agents WHERE agent_id=?', (agent_id,))
    return agent_card(row['agent_id'], row['name'], 'seller', ['quote', 'negotiate']) if row else None


def _offer(raw) -> Optional[dict]:
    offer = json.loads(raw) if isinstance(raw, str) else raw
    if not isinstance(offer, dict) or not isinstance(offer.get('price'), int):
        return None
    return {'price_paise': offer['price'], 'currency': offer.get('currency', 'INR')}


def thread_as_a2a(db, thread_id: str, *, buyer_name: str, buyer_id: str = 'buyer') -> dict:
    """The thread as A2A messages: buyer turns are role 'user' (the client agent), seller turns role 'agent'."""
    with db.tx() as c:
        t = c.one('SELECT t.thread_id, t.status, l.agent_id FROM threads t JOIN listings l ON l.listing_id=t.listing_id '
                  'WHERE t.thread_id=?', (thread_id,))
        if t is None:
            raise LookupError('Negotiation not found')
        rows = c.all('SELECT message_id, role, text, offer FROM messages WHERE thread_id=? AND role IN (?,?) '
                     'ORDER BY created_at, message_id', (thread_id, 'buyer', 'seller'))
    messages = []
    for r in rows:
        parts = [{'kind': 'text', 'text': r['text']}]
        offer = _offer(r['offer'])
        if offer:
            parts.append({'kind': 'data', 'data': {'offer': offer}})
        messages.append({'kind': 'message', 'messageId': r['message_id'], 'contextId': thread_id,
                         'role': 'user' if r['role'] == 'buyer' else 'agent', 'parts': parts})
    return {'contextId': thread_id, 'status': t['status'].lower(),
            'agents': {'buyer': agent_card(buyer_id, buyer_name, 'buyer', ['source', 'negotiate', 'pay']),
                       'seller': seller_card(db, t['agent_id'])},
            'messages': messages}


def agents_router(db):
    """Public A2A agent cards for seller agents (``GET /api/agents/{agent_id}/card``)."""
    from fastapi import APIRouter, HTTPException
    router = APIRouter(prefix='/api/agents', tags=['agents'])

    @router.get('/{agent_id}/card')
    def card(agent_id: str):
        found = seller_card(db, agent_id)
        if found is None:
            raise HTTPException(404, {'code': 'not_found', 'message': 'Agent not found'})
        return found

    return router

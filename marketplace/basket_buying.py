"""Owner-bound, atomic commands for the existing simulated P2P transaction flow."""
from contextlib import contextmanager
from copy import deepcopy
import hashlib

from marketplace.basket_repository import PostgresBasketRepository
from marketplace.basket_service import Conflict, emit
from marketplace.db import dumps, loads
from marketplace.service import Marketplace


class TransactionDatabase:
    def __init__(self, connection):
        self.connection = connection

    @contextmanager
    def tx(self):
        yield self.connection


def buying(service, owner, line_id, *, key=None, revision=None, action=None, thread_id=None):
    if not isinstance(service.repository, PostgresBasketRepository):
        raise ValueError('Buying requires the authoritative database; this discovery demo has no transaction backend')
    if action and (not key or len(key) > 200):
        raise ValueError('A valid idempotency key is required')
    fingerprint = hashlib.sha256(dumps(dict(command='buying', line_id=line_id,
        action=action, thread_id=thread_id)).encode()).hexdigest()
    with service.repository.db.tx() as c:
        row = c.one('SELECT basket_id,state FROM baskets WHERE owner_id=? FOR UPDATE', (owner,))
        if not row:
            raise KeyError('Basket not found')
        basket = loads(row['state'])
        authorization = basket.get('p2p_authorizations', {}).get(line_id)
        if not authorization:
            raise KeyError('Buying journey not found')
        need_id = authorization['need_id']
        if not c.one('SELECT need_id FROM needs WHERE need_id=? AND buyer_id=?', (need_id, owner)):
            raise KeyError('Buying journey not found')
        market = Marketplace(TransactionDatabase(c), clock=service.clock)
        rfq_row = c.one('SELECT rfq_id FROM rfqs WHERE need_id=? ORDER BY deadline DESC,rfq_id DESC LIMIT 1', (need_id,))
        if action:
            saved = basket['commands'].get(key)
            if saved:
                if saved['fingerprint'] != fingerprint:
                    raise Conflict('Idempotency key already used for another command')
                return deepcopy(saved['result'])
            if basket['revision'] != revision:
                raise Conflict('Basket revision changed')
            if action == 'request_quotes':
                if rfq_row:
                    raise Conflict('A quote request already exists for this journey')
                rfq = market.start_rfq(need_id, min_quotes=1)
                rfq_row = {'rfq_id': rfq['rfq_id']}
            elif action == 'open_quotes':
                if not rfq_row:
                    raise ValueError('Request quotes first')
                market.unseal(rfq_row['rfq_id'])
            elif action in {'negotiate', 'accept'}:
                if not rfq_row or not c.one('SELECT thread_id FROM threads WHERE thread_id=? AND rfq_id=?',
                        (thread_id, rfq_row['rfq_id'])):
                    raise KeyError('Thread not found')
                getattr(market, action)(thread_id)
            elif action in {'hold', 'confirm', 'dispute'}:
                deal = c.one('SELECT deal_id FROM deals WHERE need_id=?', (need_id,))
                if not deal:
                    raise ValueError('Accept a deal first')
                if action == 'hold':
                    market.hold(deal['deal_id'], human_approved=True)
                else:
                    getattr(market, action)(deal['deal_id'])
            else:
                raise ValueError('Unsupported buying action')
        rfq = market.rfq(rfq_row['rfq_id']) if rfq_row else None
        threads = market.threads(rfq_row['rfq_id']) if rfq_row else []
        deal = c.one('SELECT deal_id FROM deals WHERE need_id=?', (need_id,))
        selection_event = c.one("SELECT payload FROM events WHERE aggregate_id=? AND kind='discovery.completed' ORDER BY created_at,event_id LIMIT 1", (need_id,))
        selection = loads(selection_event['payload'])['rfq_candidates'][0] if selection_event else None
        result = dict(selection=selection, need_id=need_id, authorization=authorization, rfq=rfq, threads=threads,
            deal=market.deal(deal['deal_id']) if deal else None, test_mode=True, revision=basket['revision'])
        if action:
            previous_events = len(basket['events'])
            basket['revision'] += 1
            basket['updated_at'] = service.clock().isoformat()
            result['revision'] = basket['revision']
            basket['commands'][key] = dict(fingerprint=fingerprint, result=deepcopy(result))
            emit(basket, 'p2p.action_completed', line_id=line_id, action=action)
            c.execute('UPDATE baskets SET state=?::jsonb,revision=?,updated_at=now() WHERE owner_id=?',
                (dumps(basket), basket['revision'], owner))
            for entry in basket['events'][previous_events:]:
                c.execute('INSERT INTO basket_events VALUES (?,?,?,?::jsonb)',
                    (row['basket_id'], entry['sequence'], entry['kind'], dumps(entry)))
        return result

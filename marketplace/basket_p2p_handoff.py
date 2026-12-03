"""Explicit, transactional import of one selected basket unit into legacy RFQs.

This creates a saved need, never an RFQ, negotiation, deal or payment. The caller
supplies a separate bounded authorization. No shopper/model calls are made.
"""
import hashlib
import json
from uuid import uuid4

from commerce.discovery.contracts import LineRequest
from marketplace.basket_repository import PostgresBasketRepository
from marketplace.basket_service import Conflict, emit, line_at
from marketplace.db import dumps, loads, event
from marketplace.models import Limits, NeedInput, ProfileInput
from marketplace.service import Marketplace


def prepare_p2p(service, owner, key, revision, line_id, limits):
    if not isinstance(service.repository, PostgresBasketRepository):
        raise ValueError('P2P transaction entry requires the authoritative database')
    if not key or len(key) > 200:
        raise ValueError('A valid idempotency key is required')
    limits = Limits.model_validate(limits)
    limits.check(service.clock())
    fingerprint = hashlib.sha256(dumps(dict(command='p2p_need', line_id=line_id,
        limits=limits.model_dump(mode='json'))).encode()).hexdigest()
    db = service.repository.db
    market = Marketplace(db, clock=service.clock)
    with db.tx() as c:
        row = c.one('SELECT basket_id,state FROM baskets WHERE owner_id=? FOR UPDATE', (owner,))
        if not row:
            raise KeyError('Basket not found')
        basket = loads(row['state'])
        previous_events = len(basket['events'])
        saved = basket['commands'].get(key)
        if saved:
            if saved['fingerprint'] != fingerprint:
                raise Conflict('Idempotency key already used for another command')
            return saved['result']
        if revision != basket['revision']:
            raise Conflict('Basket revision changed')
        line = line_at(basket, line_id)
        request = LineRequest.model_validate(line['request'])
        if request.quantity != 1 or len(line['allocations']) != 1:
            raise ValueError('Existing P2P execution supports one unit per need; multi-unit execution is unsupported')
        if request.delivery_deadline or request.pack_size is not None or request.unresolved:
            raise ValueError('Existing P2P execution cannot enforce unresolved, pack-size or deadline requirements')
        selected_id = line['allocations'][0]['snapshot_id']
        selected = next(c['offer'] for c in line['candidates'] if c['offer']['snapshot_id'] == selected_id)
        if selected['provider_id'] != 'p2p':
            raise ValueError('Select an authoritative P2P listing first')
        if request.budget_paise is not None and limits.max_amount > request.budget_paise:
            raise ValueError('Transaction authorization exceeds the private line budget')
        # Delegated caps are private and bounded collectively; they are not a payment reservation.
        authorizations = basket.setdefault('p2p_authorizations', {})
        if line_id in authorizations:
            raise Conflict('This line already has a P2P need; continue its existing transaction')
        delegated = sum(a['max_amount'] for a in authorizations.values())
        if basket['budget_paise'] is not None and delegated + limits.max_amount > basket['budget_paise']:
            raise ValueError('Combined P2P authorizations exceed the basket budget')
        need_id = str(uuid4())
        need = NeedInput(buyer_id=owner, text=request.text, city=request.location,
            category_path=request.category, hard_attributes={k: v for k, v in request.filters.items() if k != 'product_family'},
            limits=limits).model_dump(mode='json')
        policy = dict(minimum_amount=0, maximum_amount=None, excluded_brands=request.excluded_brands,
                      product_family=request.filters.get('product_family'))
        need['_graph_policy'] = policy
        need['_need_id'] = need_id
        current = market._rfq_eligible(c, selected['product_id'], need, limits)
        if (str(current['category']), loads(current['attributes']), current['title'], current['agent_id']) != (
                selected['category'], selected['attributes'], selected['title'], selected['seller_id']):
            raise Conflict('Selected listing changed; discover and select again')
        # Owner is the authenticated canonical ID, never a client-provided fictional binding.
        c.execute('INSERT INTO buyer_agents VALUES (?,?,?) ON CONFLICT(buyer_id) DO NOTHING',
                  (owner, 'Basket owner', dumps(ProfileInput().model_dump())))
        parsed = dict(category_path=request.category, attributes={}, city=request.location,
                      user_graph={**policy, 'basket_selection': True, 'version': 2})
        c.execute('INSERT INTO needs VALUES (?,?,?,?,?)',
                  (need_id, owner, dumps(need), dumps(parsed), service.clock().isoformat()))
        saved_listing = dict(listing_id=current['listing_id'], agent_id=current['agent_id'],
            title=current['title'], category=str(current['category']), attributes=loads(current['attributes']),
            price=current['price'], stock=current['stock'], affordability='quote_required')
        selection = dict(selection_version=2, search_scope=request.category, rfq_candidates=[saved_listing],
                         shortlist=[], eligible_count=1, status='selected_for_rfq', warnings=['Transaction terms require a quote'])
        discovery_id = event(c, need_id, 'discovery.completed', selection, service.clock())
        event(c, need_id, 'need.created', {'engine': 'basket', 'category': request.category}, service.clock())
        basket['revision'] += 1
        result = dict(need_id=need_id, discovery_id=discovery_id, revision=basket['revision'], status='ready_for_explicit_rfq')
        authorizations[line_id] = dict(need_id=need_id, max_amount=limits.max_amount,
                                       expires_at=limits.expires_at.isoformat())
        basket['commands'][key] = dict(fingerprint=fingerprint, result=result)
        emit(basket, 'p2p.need_prepared', line_id=line_id, need_id=need_id, discovery_id=discovery_id)
        c.execute('UPDATE baskets SET state=?::jsonb,revision=?,updated_at=now() WHERE owner_id=?',
                  (dumps(basket), basket['revision'], owner))
        for entry in basket['events'][previous_events:]:
            c.execute('INSERT INTO basket_events VALUES (?,?,?,?::jsonb)',
                      (row['basket_id'], entry['sequence'], entry['kind'], dumps(entry)))
        return result

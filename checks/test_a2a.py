"""A2A-format view of an agent-to-agent negotiation: agent cards and Message parts, never private values."""
import json
import re

from checks.test_marketplace import env, opened  # noqa: F401  (fixtures)
from marketplace.agents.a2a import agent_card, seller_card, thread_as_a2a

PRIVATE = re.compile(r'floor|min_price|min_acceptable|\bcaps?\b|_cap|budget|ceiling')  # not 'capabilities'


def test_agent_card_shape():
    card = agent_card('buyer-1', 'Asha', 'buyer', ['negotiate'])
    assert card['protocolVersion'] == '0.3' and card['role'] == 'buyer'
    assert card['url'] == '/api/agents/buyer-1/card' and card['skills'] == [{'id': 'negotiate', 'name': 'Negotiate'}]
    assert card['capabilities'] == {'streaming': False}


def test_thread_becomes_a2a_messages(env):  # noqa: F811
    app, _, threads = opened(env)
    t = threads[0]
    app.negotiate(t['thread_id'])  # one buyer turn and the seller's reply
    out = thread_as_a2a(app.db, t['thread_id'], buyer_name='Asha')
    with app.db.tx() as c:
        n = c.one('SELECT count(*) n FROM messages WHERE thread_id=?', (t['thread_id'],))['n']
    assert out['contextId'] == t['thread_id'] and len(out['messages']) == n >= 3
    assert out['agents']['buyer']['name'] == 'Asha' and out['agents']['seller']['role'] == 'seller'
    for m in out['messages']:
        assert m['kind'] == 'message' and m['contextId'] == t['thread_id'] and m['role'] in ('user', 'agent')
        assert m['parts'][0]['kind'] == 'text'
        data = [p for p in m['parts'] if p['kind'] == 'data']
        if data:
            assert set(data[0]['data']['offer']) == {'price_paise', 'currency'}
    blob = json.dumps(out).lower()
    assert not PRIVATE.search(blob)


def test_seller_card_uses_public_fields_only(env):  # noqa: F811
    app, _, threads = opened(env)
    with app.db.tx() as c:
        row = c.one('SELECT agent_id FROM listings WHERE listing_id=?', (threads[0]['listing_id'],))
    card = seller_card(app.db, row['agent_id'])
    assert card['role'] == 'seller' and card['name']
    assert not PRIVATE.search(json.dumps(card).lower())
    assert seller_card(app.db, 'no-such-agent') is None


def test_agent_card_route(env):  # noqa: F811
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from marketplace.agents.a2a import agents_router
    app, _, threads = opened(env)
    with app.db.tx() as c:
        agent = c.one('SELECT agent_id FROM listings WHERE listing_id=?', (threads[0]['listing_id'],))['agent_id']
    web = FastAPI(); web.include_router(agents_router(app.db)); http = TestClient(web)
    assert http.get(f'/api/agents/{agent}/card').json()['role'] == 'seller'
    assert http.get('/api/agents/nobody/card').status_code == 404

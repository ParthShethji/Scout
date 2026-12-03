"""Unified basket contracts using a fake official MCP server; no account writes."""
import asyncio
import json
import httpx
import pytest
from fastapi.testclient import TestClient

from checks.test_zepto_contract import connected, login
from commerce.discovery.contracts import LineRequest
from commerce.discovery.providers import ProviderError, demo_providers
from marketplace.basket_api import create_app
from marketplace.zepto_live import LiveZeptoProvider, REVIEWED


def fixture_transport(calls, *, drift=False, serviceable=True):
    def handle(request):
        data = json.loads(request.content)
        method = data['method']
        if method == 'initialize':
            result = {'protocolVersion': '2025-06-18'}
        elif method == 'notifications/initialized':
            return httpx.Response(202)
        elif method == 'tools/list':
            result = {'tools': REVIEWED[:-1] if drift else REVIEWED}
        else:
            params = data['params']; calls.append(params)
            name = params['name']
            if name == 'list_saved_addresses':
                content = {'addresses': [{'id': 'home', 'label': 'Home', 'addressLine': 'Test address', 'addressLocality': 'Mumbai'}]}
            elif name == 'select_saved_address':
                content = {'success': serviceable, 'storeId': 'test-store', 'address': {'id': params['arguments']['addressId'], 'label': 'Home', 'addressLocality': 'Mumbai'}}
            elif name == 'search_products':
                item = {'id': 'milk', 'productVariantId': 'milk-500', 'name': 'Milk', 'price': 3000, 'availableQuantity': 5, 'packSize': '1 pack (500 ml)'}
                content = {'products': [item, item], 'query': 'milk', 'totalCount': 2}
            else:
                raise AssertionError('Cart or order tool must never execute')
            result = {'structuredContent': content}
        return httpx.Response(200, json={'jsonrpc': '2.0', 'id': data['id'], 'result': result}, headers={'mcp-session-id':'test-session'})
    return httpx.MockTransport(handle)


def setup():
    repo, conn, _ = connected()
    asyncio.run(login(conn))
    calls = []
    provider = LiveZeptoProvider(conn, transport=fixture_transport(calls))
    app = create_app(repository=repo, providers=[provider, demo_providers()[-1]], connections=conn,
                     auth=lambda: 'alice', run_worker=False)
    return repo, conn, calls, provider, app


def test_unified_basket_address_search_select_and_handoff():
    repo, conn, calls, provider, app = setup()
    with TestClient(app) as client:
        def post(path, **data):
            revision = client.get('/api/basket').json()['revision']
            response = client.post('/api/basket'+path, json={'revision': revision, **data}, headers={'Idempotency-Key':str(len(repo.read('alice')['commands']))})
            assert response.is_success, response.text
            return response.json()
        assert client.get('/api/basket/providers/zepto/addresses').json()[0]['id'] == 'home'
        post('/providers/zepto/address', address_id='home')
        result = post('/lines', lines=[{'text':'milk','location':'Mumbai','pack_size':'500','pack_unit':'ml'}, {'text':'refurbished iPhone','location':'Mumbai','sources':{'tiers':['p2p']}}])
        post('/discovery', line_ids=result['line_ids'])
        asyncio.run(app.state.basket_service.run_pending('alice'))
        basket = client.get('/api/basket').json()
        milk = basket['lines'][result['line_ids'][0]]
        phone = basket['lines'][result['line_ids'][1]]
        assert phone['discovery'] == 'matched'
        assert phone['candidates'][0]['offer']['provider_id'] == 'demo-p2p'
        assert milk['discovery'] == 'matched'
        assert len(milk['candidates']) == 1
        offer = milk['candidates'][0]['offer']
        assert offer['unit_price_paise'] == 3000 and offer['pack_size'] == '500'
        assert offer['group_fee_paise'] is None
        assert calls[-2]['name'] == 'select_saved_address'
        assert calls[-1]['arguments'] == {'query': 'milk', 'pageNumber': 0}
        post('/lines/'+milk['line_id']+'/selection', allocations=[{'snapshot_id':offer['snapshot_id'],'quantity':1}])
        group = client.get('/api/basket').json()['groups'][0]
        handoff = post('/groups/'+group['group_id']+'/handoff')
        assert handoff['links'] == [] and handoff['limitation']
        refreshed_expiry = client.get('/api/basket').json()['lines'][milk['line_id']]['candidates'][0]['offer']['expires_at']
        post('/providers/zepto/address', address_id='other')
        stale = client.get('/api/basket').json()
        assert stale['lines'][milk['line_id']]['selection'] == 'stale'
        assert not stale['groups'][0]['ready']
        assert 'provider_connections' not in stale
        response = client.post('/api/basket/lines/'+milk['line_id']+'/selection',
            json={'revision': stale['revision'], 'allocations':[{'snapshot_id': offer['snapshot_id'], 'quantity':1}]},
            headers={'Idempotency-Key':'cannot-reselect-old-address'})
        assert response.status_code == 409
        assert stale['lines'][milk['line_id']]['candidates'][0]['offer']['expires_at'] == refreshed_expiry
        with pytest.raises(ProviderError, match='context_changed'):
            from commerce.discovery.contracts import DiscoveryOffer
            asyncio.run(provider.refresh('alice', LineRequest(text='milk',location='Mumbai').public(), DiscoveryOffer.model_validate(offer)))
    assert {c['name'] for c in calls} == {'list_saved_addresses','select_saved_address','search_products'}


def test_address_is_required_owner_bound_and_must_match_line():
    repo, conn, calls, provider, app = setup()
    request = LineRequest(text='milk',location='Mumbai',budget_paise=9999999).public()
    with pytest.raises(ProviderError, match='delivery_address_required'):
        asyncio.run(provider.search('alice',request))
    with pytest.raises(ProviderError, match='authentication_required'):
        asyncio.run(provider.addresses('bob'))
    repo.mutate('alice',lambda b:b['provider_connections']['zepto'].update(delivery={'address_id':'home','city':'Delhi','version':'one'}))
    with pytest.raises(ProviderError, match='delivery_location_mismatch'):
        asyncio.run(provider.search('alice',request))
    assert calls == []


@pytest.mark.parametrize('drift,serviceable,expected', [(True,True,'schema_incompatible'),(False,False,'location_unavailable')])
def test_no_search_when_schema_or_address_is_unverified(drift,serviceable,expected):
    repo, conn, calls, provider, app = setup()
    repo.mutate('alice',lambda b:b['provider_connections']['zepto'].update(delivery={'address_id':'home','city':'Mumbai','version':'one'}))
    provider.transport = fixture_transport(calls,drift=drift,serviceable=serviceable)
    with pytest.raises(ProviderError,match=expected):
        asyncio.run(provider.search('alice',LineRequest(text='milk',location='Mumbai').public()))
    assert all(c['name'] != 'search_products' for c in calls)

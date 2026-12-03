"""OAuth and MCP contract tests use fake HTTP responses only, never a Zepto account."""
import asyncio
import json
import logging
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

pytest.importorskip('cryptography')
from cryptography.fernet import Fernet

from commerce.discovery.contracts import LineRequest
from commerce.discovery.providers import ProviderError
from marketplace.basket_api import RedactOAuthQuery
from marketplace.basket_repository import MemoryBasketRepository
from marketplace.zepto_connection import ZeptoConnections
from marketplace.zepto_provider import ZeptoProvider, schema_fingerprint


def run(coroutine):
    return asyncio.run(coroutine)


TOOLS = [{'name': 'fixture_catalog_search', 'inputSchema': {
    'type': 'object', 'properties': {'q': {'type': 'string'}, 'city': {'type': 'string'}},
    'required': ['q', 'city'], 'additionalProperties': False}}]


def contract():
    return dict(schema_fingerprint=schema_fingerprint(TOOLS), search_tool='fixture_catalog_search',
                reviewed_read_only=True, request_scoped_location=True, arguments={'q': 'text', 'city': 'location'},
                rows_path='items', fields={'product_id': 'id', 'title': 'name', 'unit_price': 'price',
                'available_quantity': 'stock', 'serviceable': 'deliverable', 'handoff_url': 'url'},
                price_unit='INR', handoff_hosts=['www.zepto.com'])


def connected():
    repository = MemoryBasketRepository()
    requests = []
    def oauth(request):
        requests.append(request)
        if request.url.path == '/register':
            body = json.loads(request.content)
            assert 'tools:write' not in body['scope'] and 'order:manage' not in body['scope']
            return httpx.Response(201, json={'client_id': 'fixture-client', 'token_endpoint_auth_method': 'none'})
        if request.url.path == '/token':
            body = parse_qs(request.content.decode())
            assert body['resource'] == ['https://mcp.zepto.co.in']
            if body['grant_type'] == ['authorization_code']:
                assert body['code_verifier']
            return httpx.Response(200, json={'access_token': 'fixture-private-token', 'refresh_token': 'fixture-private-refresh',
                                            'token_type': 'Bearer', 'expires_in': 3600})
        if request.url.path == '/revoke':
            return httpx.Response(200)
        raise AssertionError('Unexpected endpoint')
    connections = ZeptoConnections(repository, Fernet.generate_key(), 'http://127.0.0.1/callback', transport=httpx.MockTransport(oauth))
    return repository, connections, requests


async def login(connections, owner='alice'):
    result = await connections.connect(owner, 'fixture-browser-session')
    params = parse_qs(urlparse(result['authorization_url']).query)
    await connections.callback(params['state'][0], 'fixture-code', 'fixture-browser-session', 'https://auth.zepto.co.in')
    return params


def test_oauth_pkce_owner_session_and_one_use_state():
    repo, connections, requests = connected()
    async def execute():
        result = await connections.connect('alice', 'browser')
        params = parse_qs(urlparse(result['authorization_url']).query)
        assert params['code_challenge_method'] == ['S256']
        with pytest.raises(ProviderError, match='state'):
            await connections.callback(params['state'][0], 'code', 'wrong-browser', 'https://auth.zepto.co.in')
        assert len(requests) == 1  # No token exchange on a bad session.
        await connections.callback(params['state'][0], 'code', 'browser', 'https://auth.zepto.co.in')
        with pytest.raises(ProviderError, match='state'):
            await connections.callback(params['state'][0], 'code', 'browser', 'https://auth.zepto.co.in')
        assert connections.status('bob')['state'] == 'disconnected'
        assert 'fixture-private-token' not in json.dumps(repo.read('alice'))
        assert (await connections.credentials('alice'))[1] == 'fixture-private-token'
    run(execute())


def test_disconnect_erases_local_tokens_and_revokes_remote():
    repo, connections, requests = connected()
    async def execute():
        await login(connections)
        result = await connections.disconnect('alice')
        assert result == {'state': 'disconnected', 'remote_revocation_confirmed': True}
        with pytest.raises(ProviderError, match='authentication'):
            await connections.credentials('alice')
        assert 'secret' not in repo.read('alice')['provider_connections']['zepto']
    run(execute())


def mcp_transport(tool_calls, tools=TOOLS):
    def handler(request):
        assert request.headers['authorization'] == 'Bearer fixture-private-token'
        data = json.loads(request.content)
        method = data['method']
        if method == 'initialize':
            result = {'protocolVersion': '2025-06-18', 'capabilities': {}, 'serverInfo': {'name': 'fixture', 'version': '1'}}
        elif method == 'notifications/initialized':
            return httpx.Response(202)
        elif method == 'tools/list':
            result = {'tools': tools}
        elif method == 'tools/call':
            tool_calls.append(data['params'])
            assert data['params']['name'] == 'fixture_catalog_search'
            result = {'structuredContent': {'items': [dict(id='milk', name='Milk 500 ml', price='32.50', stock=3,
                        deliverable=True, url='https://unreviewed.example/checkout')]}}
        else:
            raise AssertionError('An unreviewed operation was attempted')
        return httpx.Response(200, json={'jsonrpc': '2.0', 'id': data['id'], 'result': result})
    return httpx.MockTransport(handler)


def test_reviewed_schema_search_has_no_private_amounts_and_unknown_fees():
    repo, connections, _ = connected()
    calls = []
    async def execute():
        await login(connections)
        provider = ZeptoProvider(connections, contract(), transport=mcp_transport(calls))
        offers = await provider.search('alice', LineRequest(text='milk', location='Mumbai', budget_paise=9876543).public())
        assert offers[0].unit_price_paise == 3250
        assert offers[0].group_fee_paise is None and offers[0].handoff_url is None
        assert offers[0].connection_id == connections.status('alice')['connection_id']
        assert '9876543' not in json.dumps(calls)
    run(execute())


def test_schema_drift_and_unreviewed_tools_never_execute():
    _, connections, _ = connected()
    calls = []
    async def execute():
        await login(connections)
        provider = ZeptoProvider(connections, contract(), transport=mcp_transport(calls, tools=TOOLS + [{'name': 'new_tool'}]))
        with pytest.raises(ProviderError, match='schema_incompatible'):
            await provider.search('alice', LineRequest(text='milk', location='Mumbai').public())
        assert calls == []
        provider = ZeptoProvider(connections, transport=mcp_transport(calls))
        with pytest.raises(ProviderError, match='unsupported_capability'):
            await provider.search('alice', LineRequest(text='milk', location='Mumbai').public())
    run(execute())


def test_inspection_does_not_execute_a_tool():
    _, connections, _ = connected()
    calls = []
    async def execute():
        await login(connections)
        result = await ZeptoProvider(connections, transport=mcp_transport(calls)).inspect('alice')
        assert result['schema_fingerprint'] == schema_fingerprint(TOOLS)
        assert result['search_enabled'] is False and calls == []
    run(execute())


def test_access_logs_strip_oauth_query():
    record = logging.LogRecord('uvicorn.access', logging.INFO, '', 0, '%s %s %s %s %s',
        ('127.0.0.1', 'GET', '/callback?code=PRIVATE&state=PRIVATE', '1.1', 200), None)
    assert RedactOAuthQuery().filter(record)
    assert 'PRIVATE' not in record.getMessage()


def test_wrong_issuer_cannot_exchange_code():
    _, connections, calls = connected()
    async def execute():
        result = await connections.connect('alice', 'browser')
        state = parse_qs(urlparse(result['authorization_url']).query)['state'][0]
        with pytest.raises(ProviderError, match='issuer'):
            await connections.callback(state, 'code', 'browser', 'https://unexpected.example')
        assert len(calls) == 1
    run(execute())


def test_connection_commit_conflict_preserves_existing_connection():
    from marketplace.basket_service import BasketService, Conflict
    from commerce.discovery.coordinator import Coordinator
    repo, connections, _ = connected()
    service = BasketService(repo, Coordinator([]))
    async def execute():
        await login(connections)
        previous = connections.status('alice')['connection_id']
        service.set_budget('alice', 'budget', 0, 10000)
        def commit(row, result):
            def apply(basket):
                basket['provider_connections']['zepto'] = row
                return result
            return service._command('alice', 'connect', {'command': 'connect'}, 0, apply)
        with pytest.raises(Conflict):
            await connections.connect('alice', 'browser', commit=commit)
        assert connections.status('alice')['connection_id'] == previous
        assert (await connections.credentials('alice'))[1] == 'fixture-private-token'
    run(execute())


def test_inspection_reports_reviewed_contract_and_drift():
    _, connections, _ = connected()
    async def execute():
        await login(connections)
        provider = ZeptoProvider(connections, contract(), transport=mcp_transport([]))
        assert (await provider.inspect('alice'))['search_enabled'] is True
        assert connections.status('alice')['state'] == 'reviewed'
        provider.transport = mcp_transport([], tools=TOOLS + [{'name': 'new_tool'}])
        assert (await provider.inspect('alice'))['search_enabled'] is False
        assert connections.status('alice')['state'] == 'connected_unreviewed'
    run(execute())


def test_registration_forbidden_is_actionable_and_does_not_save_connection():
    repo = MemoryBasketRepository()
    conn = ZeptoConnections(repo, Fernet.generate_key(), 'http://127.0.0.1/callback',
        transport=httpx.MockTransport(lambda request: httpx.Response(403, text='Forbidden')))
    with pytest.raises(ProviderError, match='oauth_registration_forbidden'):
        run(conn.connect('alice', 'browser'))
    assert conn.status('alice')['state'] == 'disconnected'


@pytest.mark.parametrize('path', ['/callback', '/oauth/callback', '/api/basket/providers/zepto/callback'])
def test_all_oauth_callback_aliases_redact_queries(path):
    record = logging.LogRecord('uvicorn.access', logging.INFO, '', 0, '%s %s %s %s %s',
        ('127.0.0.1', 'GET', path+'?code=PRIVATE&state=PRIVATE', '1.1', 200), None)
    RedactOAuthQuery().filter(record)
    assert 'PRIVATE' not in record.getMessage()

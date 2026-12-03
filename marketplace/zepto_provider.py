"""Official MCP transport with an explicit, server-owned reviewed tool contract.

No Zepto search tool names or response fields are assumed. Until a live schema
has been inspected and a matching contract configured, search is unsupported.
"""
from __future__ import annotations

import hashlib
import json
from datetime import timedelta
from decimal import Decimal
from urllib.parse import urlparse

import httpx

from commerce.discovery.contracts import DiscoveryOffer, now
from commerce.discovery.providers import ProviderError
from marketplace.zepto_connection import MCP


def schema_fingerprint(tools):
    return hashlib.sha256(json.dumps(sorted(tools, key=lambda t: t['name']), sort_keys=True).encode()).hexdigest()


class MCPSession:
    def __init__(self, token, transport=None, *, endpoint=MCP):
        self.endpoint = endpoint
        self.client = httpx.AsyncClient(timeout=10, transport=transport, follow_redirects=False)
        self.headers = {'Authorization': 'Bearer ' + token, 'Accept': 'application/json, text/event-stream',
                        'MCP-Protocol-Version': '2025-06-18'}
        self.counter = 0

    async def __aenter__(self):
        try:
            result = await self.rpc('initialize', {'protocolVersion': '2025-06-18', 'capabilities': {},
                'clientInfo': {'name': 'relay-discovery', 'version': '1.0'}})
            if result.get('protocolVersion') != '2025-06-18':
                raise ProviderError('unsupported_protocol_version')
            await self.rpc('notifications/initialized', notification=True)
            return self
        except BaseException:
            await self.client.aclose()
            raise

    async def __aexit__(self, *_):
        await self.client.aclose()

    async def rpc(self, method, params=None, notification=False):
        self.counter += 1
        payload = {'jsonrpc': '2.0', 'method': method}
        if params is not None:
            payload['params'] = params
        if not notification:
            payload['id'] = self.counter
        async with self.client.stream('POST', self.endpoint, headers=self.headers, json=payload) as response:
            if response.status_code in {401, 403}:
                raise ProviderError('authentication_required')
            if response.status_code == 429 or response.status_code >= 500:
                raise ProviderError('transport_unavailable', transient=True)
            if not response.is_success:
                raise ProviderError('mcp_request_failed')
            session = response.headers.get('mcp-session-id')
            if session:
                self.headers['Mcp-Session-Id'] = session
            if notification:
                return {}
            if 'application/json' in response.headers.get('content-type', ''):
                message = json.loads(await response.aread())
            else:
                chunks = []
                message = None
                async for line in response.aiter_lines():
                    if line.startswith('data:'):
                        chunks.append(line[5:].strip())
                    elif not line and chunks:
                        candidate = json.loads('\n'.join(chunks))
                        chunks = []
                        if candidate.get('id') == self.counter:
                            message = candidate
                            break
                if message is None:
                    raise ProviderError('malformed_mcp_response')
            if message.get('id') != self.counter or 'error' in message or 'result' not in message:
                raise ProviderError('mcp_rpc_failed')
            return message['result']

    async def tools(self):
        tools, cursor = [], None
        for _ in range(10):
            result = await self.rpc('tools/list', {'cursor': cursor} if cursor else {})
            tools.extend(result['tools'])
            cursor = result.get('nextCursor')
            if not cursor:
                return tools
        raise ProviderError('tool_catalog_too_large')


def field(value, path):
    if not path:
        return value
    for part in path.split('.'):
        if not isinstance(value, dict) or part not in value:
            return None
        value = value[part]
    return value


def money(value, unit):
    if value is None:
        return None
    if isinstance(value, bool):
        raise ProviderError('invalid_price')
    number = Decimal(str(value)) * (100 if unit == 'INR' else 1)
    if not number.is_finite() or number < 0 or number != number.to_integral_value():
        raise ProviderError('invalid_price')
    return int(number)


class ZeptoProvider:
    provider_id = 'zepto'
    tier = 'quick_commerce'
    concurrency = 1

    def __init__(self, connections, reviewed_contract=None, *, transport=None):
        self.connections, self.contract, self.transport = connections, reviewed_contract, transport

    async def inspect(self, owner):
        connection_id, token = await self.connections.credentials(owner)
        async with MCPSession(token, self.transport) as session:
            tools = await session.tools()
        digest = schema_fingerprint(tools)
        contract = self.contract or {}
        enabled = (digest == contract.get('schema_fingerprint')
            and contract.get('reviewed_read_only') is True
            and contract.get('request_scoped_location') is True
            and 'location' in contract.get('arguments', {}).values()
            and any(t['name'] == contract.get('search_tool') for t in tools))
        def save(basket):
            row = basket['provider_connections']['zepto']
            if row['connection_id'] != connection_id or row['status'] == 'disconnected':
                raise ProviderError('connection_revoked')
            row['schema_fingerprint'] = digest
            row['status'] = 'reviewed' if enabled else 'connected_unreviewed'
        self.connections.repository.mutate(owner, save)
        return {'schema_fingerprint': digest, 'tools': tools, 'search_enabled': enabled,
                'review_required': None if enabled else 'Configure a reviewed server-owned normalization contract before search'}

    async def search(self, owner, request):
        if not self.contract:
            raise ProviderError('unsupported_capability')
        contract = self.contract
        if not contract.get('request_scoped_location') or 'location' not in contract.get('arguments', {}).values():
            raise ProviderError('unsupported_location_context')
        if not request.location:
            raise ProviderError('location_required')
        connection_id, token = await self.connections.credentials(owner)
        async with MCPSession(token, self.transport) as session:
            tools = await session.tools()
            if schema_fingerprint(tools) != contract.get('schema_fingerprint'):
                raise ProviderError('schema_incompatible')
            tool = next((t for t in tools if t['name'] == contract.get('search_tool')), None)
            if not tool or contract.get('reviewed_read_only') is not True:
                raise ProviderError('unsupported_capability')
            public_values = {'text': request.text, 'location': request.location, 'quantity': request.quantity}
            if any(source not in public_values for source in contract['arguments'].values()):
                raise ProviderError('invalid_reviewed_contract')
            arguments = {argument: public_values[source] for argument, source in contract['arguments'].items()}
            from jsonschema import validate, ValidationError
            try:
                validate(arguments, tool['inputSchema'])
            except ValidationError:
                raise ProviderError('schema_incompatible') from None
            result = await session.rpc('tools/call', {'name': tool['name'], 'arguments': arguments})
            if result.get('isError'):
                raise ProviderError('provider_search_failed')
            content = result.get('structuredContent')
            if content is None:
                texts = [b['text'] for b in result.get('content', []) if b.get('type') == 'text']
                if len(texts) != 1:
                    raise ProviderError('schema_incompatible')
                content = json.loads(texts[0])
            rows = field(content, contract.get('rows_path', ''))
            if not isinstance(rows, list):
                raise ProviderError('schema_incompatible')
            offers = [self.normalize(row, request, connection_id) for row in rows]
        current = self.connections.record(owner)
        if current['connection_id'] != connection_id or current['status'] not in {'connected_unreviewed', 'reviewed'}:
            raise ProviderError('connection_revoked')
        return offers

    def normalize(self, row, request, connection_id):
        contract = self.contract
        values = {name: field(row, path) for name, path in contract.get('fields', {}).items()}
        product_id, title = values.get('product_id'), values.get('title')
        if not isinstance(product_id, str) or not isinstance(title, str):
            raise ProviderError('schema_incompatible')
        price_unit = contract.get('price_unit')
        if price_unit not in {'INR', 'paise'}:
            raise ProviderError('invalid_reviewed_contract')
        available = values.get('available_quantity')
        if available is not None and (type(available) is not int or available < 0):
            raise ProviderError('schema_incompatible')
        link = values.get('handoff_url')
        if link and (urlparse(link).scheme != 'https' or urlparse(link).hostname not in contract.get('handoff_hosts', [])):
            link = None
        observed = now()
        expiry = observed + timedelta(seconds=60)
        if values.get('expires_at'):
            from datetime import datetime
            provider_expiry = datetime.fromisoformat(values['expires_at'].replace('Z', '+00:00'))
            if provider_expiry.tzinfo is None:
                raise ProviderError('schema_incompatible')
            expiry = min(expiry, provider_expiry)
        attributes = values.get('attributes')
        if attributes is not None and not isinstance(attributes, dict):
            raise ProviderError('schema_incompatible')
        return DiscoveryOffer(provider_id='zepto', tier='quick_commerce', connection_id=connection_id,
            product_id=product_id, variant_id=values.get('variant_id'), title=title,
            category=values.get('category'), attributes=attributes or {}, available_quantity=available,
            pack_size=values.get('pack_size'), pack_unit=values.get('pack_unit'),
            unit_price_paise=money(values.get('unit_price'), price_unit),
            group_fee_paise=money(values.get('group_fee'), price_unit),
            minimum_order_paise=money(values.get('minimum_order'), price_unit),
            serviceable=values.get('serviceable') if type(values.get('serviceable')) is bool else None,
            location=request.location, delivery_by=values.get('delivery_by'), observed_at=observed,
            expires_at=expiry, handoff_url=link)

    async def refresh(self, owner, request, offer):
        if self.connections.status(owner)['connection_id'] != offer.connection_id:
            raise ProviderError('connection_changed')
        offers = await self.search(owner, request)
        result = next((o for o in offers if (o.product_id, o.variant_id) == (offer.product_id, offer.variant_id)), None)
        if result is None:
            raise ProviderError('unavailable')
        return result

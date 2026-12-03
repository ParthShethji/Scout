"""Reviewed Zepto address + catalog flow. No cart, payment or order tools."""
from pathlib import Path
import json
import re

from commerce.discovery.contracts import identity
from commerce.discovery.providers import ProviderError
from marketplace.zepto_provider import MCPSession, ZeptoProvider, schema_fingerprint

REVIEWED = json.loads(Path(__file__).with_name('zepto_reviewed_tools.json').read_text())


class LiveZeptoProvider(ZeptoProvider):
    def __init__(self, connections, *, transport=None):
        super().__init__(connections, dict(price_unit='paise', fields={
            'product_id': 'id', 'variant_id': 'productVariantId', 'title': 'name',
            'unit_price': 'price', 'available_quantity': 'availableQuantity'}), transport=transport)

    async def checked_session(self, session):
        tools = await session.tools()
        names = {t['name'] for t in REVIEWED}
        selected = [{k: t[k] for k in ('name', 'inputSchema', 'outputSchema') if k in t}
                    for t in tools if t['name'] in names]
        if schema_fingerprint(selected) != schema_fingerprint(REVIEWED):
            raise ProviderError('schema_incompatible')
        return tools

    async def call(self, session, name, arguments):
        # This allowlist also prevents tool descriptions from expanding capabilities.
        from jsonschema import validate
        tool = next((t for t in REVIEWED if t['name'] == name), None)
        if not tool:
            raise ProviderError('unsupported_capability')
        validate(arguments, tool['inputSchema'])
        result = await session.rpc('tools/call', {'name': name, 'arguments': arguments})
        if result.get('isError'):
            raise ProviderError('provider_request_failed')
        content = result.get('structuredContent')
        if not isinstance(content, dict):
            raise ProviderError('schema_incompatible')
        if 'outputSchema' in tool:
            validate(content, tool['outputSchema'])
        return content

    async def inspect(self, owner):
        _, token = await self.connections.credentials(owner)
        async with MCPSession(token, self.transport) as session:
            await self.checked_session(session)
        return {'search_enabled': True, 'location_required': not bool(self.connections.record(owner).get('delivery'))}

    async def addresses(self, owner):
        _, token = await self.connections.credentials(owner)
        async with MCPSession(token, self.transport) as session:
            await self.checked_session(session)
            result = await self.call(session, 'list_saved_addresses', {})
        addresses = result.get('addresses')
        if not isinstance(addresses, list):
            raise ProviderError('schema_incompatible')
        return [{'id': a['id'], 'label': a['label'], 'address': a['addressLine'],
                 'city': a['addressLocality']} for a in addresses]

    async def choose_address(self, owner, address_id, commit):
        connection_id, token = await self.connections.credentials(owner)
        async with MCPSession(token, self.transport) as session:
            await self.checked_session(session)
            result = await self.call(session, 'select_saved_address', {'addressId': address_id})
        address = result.get('address', {})
        if result.get('success') is not True or not result.get('storeId') or address.get('id') != address_id:
            raise ProviderError('location_unavailable')
        delivery = dict(address_id=address_id, label=address['label'], city=address['addressLocality'], version=identity())
        return commit(connection_id, delivery)

    async def search(self, owner, request):
        connection_id, token = await self.connections.credentials(owner)
        delivery = self.connections.record(owner).get('delivery')
        if not delivery:
            raise ProviderError('delivery_address_required')
        if not request.location or request.location.casefold() != delivery['city'].casefold():
            raise ProviderError('delivery_location_mismatch')
        async with MCPSession(token, self.transport) as session:
            await self.checked_session(session)
            result = await self.call(session, 'select_saved_address', {'addressId': delivery['address_id']})
            if (result.get('success') is not True or not result.get('storeId')
                    or result.get('address', {}).get('id') != delivery['address_id']):
                raise ProviderError('location_unavailable')
            content = await self.call(session, 'search_products', {'query': request.text, 'pageNumber': 0})
        current = self.connections.record(owner)
        if (not current or current['connection_id'] != connection_id
                or current.get('delivery') != delivery or current['status'] not in {'reviewed', 'connected_unreviewed'}):
            raise ProviderError('connection_changed')
        offers, seen = [], set()
        for row in content['products']:
            offer = self.normalize(row, request, connection_id + ':' + delivery['version'])
            key = (offer.product_id, offer.variant_id)
            if key in seen:
                continue
            seen.add(key)
            pack = re.fullmatch(r'(?:1 pack\s*\()?\s*(\d+(?:\.\d+)?)\s*(ml|l|g|kg|unit)\s*\)?', row.get('packSize') or '', re.I)
            if pack:
                offer.pack_size, offer.pack_unit = pack[1], pack[2].lower()
            offer.serviceable = True
            offer.warnings = ['Delivery fees and minimum order are confirmed on Zepto.']
            offers.append(offer)
        return offers

    async def refresh(self, owner, request, offer):
        current = self.connections.record(owner) or {}
        context = current.get('connection_id', '') + ':' + current.get('delivery', {}).get('version', '')
        if context != offer.connection_id:
            raise ProviderError('delivery_context_changed')
        result = next((item for item in await self.search(owner, request)
                       if (item.product_id, item.variant_id) == (offer.product_id, offer.variant_id)), None)
        if result is None:
            raise ProviderError('unavailable')
        return result

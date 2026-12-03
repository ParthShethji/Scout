"""Reviewed, read-only Instamart address and product discovery adapter."""
import json
import re
from decimal import Decimal
from datetime import timedelta
from pathlib import Path

from commerce.discovery.contracts import DiscoveryOffer, identity, now
from commerce.discovery.providers import ProviderError
from marketplace.instamart_connection import MCP
from marketplace.zepto_provider import MCPSession, money, schema_fingerprint

REVIEWED = json.loads(Path(__file__).with_name('instamart_reviewed_tools.json').read_text())


class InstamartProvider:
    provider_id = 'instamart'
    tier = 'quick_commerce'
    concurrency = 1

    def __init__(self, connections, *, transport=None):
        self.connections, self.transport = connections, transport

    def session(self, token):
        return MCPSession(token, self.transport, endpoint=MCP)

    async def checked(self, session):
        names = {t['name'] for t in REVIEWED}
        selected = [{k: t[k] for k in ('name', 'inputSchema')} for t in await session.tools() if t['name'] in names]
        if schema_fingerprint(selected) != schema_fingerprint(REVIEWED):
            raise ProviderError('schema_incompatible')

    async def call(self, session, name, arguments):
        from jsonschema import validate, ValidationError
        tool = next((t for t in REVIEWED if t['name'] == name), None)
        if tool is None:
            raise ProviderError('unsupported_capability')
        try:
            validate(arguments, tool['inputSchema'])
        except ValidationError:
            raise ProviderError('invalid_provider_arguments') from None
        result = await session.rpc('tools/call', {'name': name, 'arguments': arguments})
        if result.get('isError'):
            raise ProviderError('provider_request_failed')
        content = result.get('structuredContent')
        if not isinstance(content, dict):
            raise ProviderError('schema_incompatible')
        return content

    async def inspect(self, owner):
        _, token = await self.connections.credentials(owner)
        async with self.session(token) as session:
            await self.checked(session)
        return {'search_enabled': True, 'location_required': not bool(self.connections.record(owner).get('delivery'))}

    async def addresses(self, owner):
        connection_id, token = await self.connections.credentials(owner)
        addresses = []
        async with self.session(token) as session:
            await self.checked(session)
            for page in range(1, 21):
                result = await self.call(session, 'get_addresses', {'page': page, 'pageSize': 10})
                rows = result.get('addresses')
                if not isinstance(rows, list):
                    raise ProviderError('schema_incompatible')
                for row in rows:
                    if not all(isinstance(row.get(k), str) for k in ('id', 'addressLine')):
                        raise ProviderError('schema_incompatible')
                    # Swiggy currently returns formatted addresses, not a city field.
                    # Show the derived locality to the user before explicit selection.
                    parts = [part.strip() for part in row['addressLine'].split(',')]
                    city = parts[-3] if len(parts) >= 3 and parts[-1].casefold() == 'india' else None
                    addresses.append(dict(id=row['id'], label=row.get('addressTag') or row.get('addressCategory') or 'Saved address',
                                          address=row['addressLine'], city=city))
                if result.get('pagination', {}).get('hasMore') is not True:
                    break
            else:
                raise ProviderError('address_catalog_too_large')
        self.verify_current(owner, connection_id)
        return addresses

    def verify_current(self, owner, connection_id, delivery=None):
        row = self.connections.record(owner) or {}
        if (row.get('connection_id') != connection_id or row.get('status') not in {'reviewed', 'connected_unreviewed'}
                or delivery is not None and row.get('delivery') != delivery):
            raise ProviderError('connection_changed')

    async def choose_address(self, owner, address_id, commit):
        connection_id, _ = await self.connections.credentials(owner)
        address = next((a for a in await self.addresses(owner) if a['id'] == address_id), None)
        if address is None:
            raise ProviderError('address_not_found')
        if not address['city']:
            raise ProviderError('address_locality_unverified')
        self.verify_current(owner, connection_id)
        return commit(connection_id, dict(address_id=address_id, label=address['label'], city=address['city'], version=identity()))

    async def search(self, owner, request):
        connection_id, token = await self.connections.credentials(owner)
        delivery = self.connections.record(owner).get('delivery')
        if not delivery:
            raise ProviderError('delivery_address_required')
        if not request.location or request.location.casefold() != delivery['city'].casefold():
            raise ProviderError('delivery_location_mismatch')
        async with self.session(token) as session:
            await self.checked(session)
            result = await self.call(session, 'search_products', {'addressId': delivery['address_id'], 'query': request.text, 'offset': 0})
        self.verify_current(owner, connection_id, delivery)
        rows = result.get('products')
        if not isinstance(rows, list):
            raise ProviderError('schema_incompatible')
        offers, seen = [], set()
        for product in rows:
            variations = product.get('variations')
            if not isinstance(variations, list):
                raise ProviderError('schema_incompatible')
            for variant in variations:
                offer = self.normalize(product, variant, request, connection_id + ':' + delivery['version'])
                if (offer.product_id, offer.variant_id) not in seen:
                    seen.add((offer.product_id, offer.variant_id))
                    offers.append(offer)
        return offers

    def normalize(self, product, variant, request, context):
        if not all(isinstance(variant.get(k), str) and variant[k] for k in ('spinId', 'skuId', 'displayName')):
            raise ProviderError('schema_incompatible')
        available = variant.get('isInStockAndAvailable')
        limit = variant.get('maxQuantity')
        if limit is not None and (type(limit) is not int or limit < 0):
            raise ProviderError('schema_incompatible')
        description = variant.get('quantityDescription') or ''
        if not isinstance(description, str):
            raise ProviderError('schema_incompatible')
        pack = re.fullmatch(r'\s*(\d+(?:\.\d+)?)\s*(ml|ltr|l|g|kg|unit)(?:\s*x\s*(\d+))?\s*', description, re.I)
        size, unit = None, None
        if pack:
            size = Decimal(pack[1]) * int(pack[3] or 1)
            unit = 'l' if pack[2].lower() == 'ltr' else pack[2].lower()
            if size <= 0:
                raise ProviderError('schema_incompatible')
        brand = variant.get('brandName') or product.get('brand')
        warnings = ['Delivery fees and minimum order are confirmed on Instamart.',
                    'Quantity availability is bounded by the provider order limit; it is not an inventory count.']
        if product.get('isPromoted') is True:
            warnings.append('Sponsored product')
        observed = now()
        return DiscoveryOffer(provider_id=self.provider_id, tier=self.tier, connection_id=context,
            product_id=variant['spinId'], variant_id=variant['skuId'],
            title=variant['displayName'] + (' · ' + description if description else ''),
            attributes={'brand': brand} if isinstance(brand, str) else {},
            pack_size=size, pack_unit=unit,
            unit_price_paise=money((variant.get('price') or {}).get('offerPrice'), 'INR'),
            available_quantity=0 if available is False else limit if available is True else None,
            serviceable=available if type(available) is bool else None, location=request.location,
            observed_at=observed, expires_at=observed + timedelta(seconds=60), warnings=warnings)

    async def refresh(self, owner, request, offer):
        row = self.connections.record(owner) or {}
        if offer.connection_id != row.get('connection_id', '') + ':' + row.get('delivery', {}).get('version', ''):
            raise ProviderError('delivery_context_changed')
        result = next((o for o in await self.search(owner, request)
                       if (o.product_id, o.variant_id) == (offer.product_id, offer.variant_id)), None)
        if result is None:
            raise ProviderError('unavailable')
        return result

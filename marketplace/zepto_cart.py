"""Reviewed Zepto cart boundary: view_cart / update_cart only.

Contract provenance (see zepto_cart_tools.json):
- Input schemas of all seven cart/order/payment tools are copied verbatim from
  an authenticated live tools/list of zepto-mcp-server 1.0.0 (protocol
  2025-06-18) recorded on 2026-10-15. They are re-checked on every session.
- None of these tools advertises an outputSchema. CART_OUTPUT below matches a
  live view_cart response captured on 2026-12-06 (items under ``items``).
  Anything else fails closed.

Each tool is pinned separately: a drifted cart tool disables only that tool,
never catalog search, and never falls back to guessing arguments.
Order and payment tools are not callable from this module; see zepto_order_gate.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from commerce.discovery.providers import ProviderError
from marketplace.zepto_provider import MCPSession, schema_fingerprint

CONTRACT = {t['name']: t for t in json.loads(Path(__file__).with_name('zepto_cart_tools.json').read_text())}
CART_TOOLS = frozenset({'view_cart', 'update_cart'})
ORDER_TOOLS = frozenset({'get_payment_methods', 'create_order', 'create_upi_reserve_pay_order',
                         'check_payment_status', 'get_order_detail'})
if set(CONTRACT) != CART_TOOLS | ORDER_TOOLS:
    raise RuntimeError('zepto_cart_tools.json does not match the reviewed tool set')
INPUT_SCHEMAS_VERIFIED = 'live tools/list, zepto-mcp-server 1.0.0, recorded 2026-10-15'
OUTPUT_SHAPES_VERIFIED = 'live view_cart response shape, recorded 2026-12-06'
# view_cart returns {items: [{productVariantId, storeProductId, quantity, name, price (paise), ...}],
# isEmpty, totalItems}. update_cart's *input* still uses cartItems.
CART_OUTPUT = {'items_key': 'items'}
MAX_LINE_QUANTITY = 20


def pinned(tool):
    return {k: tool[k] for k in ('name', 'inputSchema', 'outputSchema') if k in tool}


def enabled_tools(live_tools):
    """Names whose live schema exactly equals the reviewed schema."""
    live = {t.get('name'): t for t in live_tools}
    return frozenset(name for name, tool in CONTRACT.items()
                     if name in live and schema_fingerprint([pinned(live[name])]) == schema_fingerprint([pinned(tool)]))


def content_of(result):
    if result.get('isError'):
        raise ProviderError('provider_request_failed')
    content = result.get('structuredContent')
    if content is None:
        texts = [b.get('text') for b in result.get('content', []) if b.get('type') == 'text']
        if len(texts) != 1:
            raise ProviderError('schema_incompatible')
        try:
            content = json.loads(texts[0])
        except (TypeError, ValueError):
            raise ProviderError('schema_incompatible') from None
    if not isinstance(content, dict):
        raise ProviderError('schema_incompatible')
    return content


def parse_cart(content):
    rows = content.get(CART_OUTPUT['items_key'])
    if not isinstance(rows, list):
        raise ProviderError('schema_incompatible')
    items = []
    for row in rows:
        if not isinstance(row, dict):
            raise ProviderError('schema_incompatible')
        pvid, spid, quantity = row.get('productVariantId'), row.get('storeProductId'), row.get('quantity')
        if not isinstance(pvid, str) or not isinstance(spid, str) or not pvid or not spid:
            raise ProviderError('schema_incompatible')
        if isinstance(quantity, bool) or not isinstance(quantity, (int, float)) or quantity != int(quantity) or quantity < 0:
            raise ProviderError('schema_incompatible')
        price = row.get('price')
        if price is not None and (isinstance(price, bool) or not isinstance(price, (int, float))
                                  or price != int(price) or price < 0):
            raise ProviderError('schema_incompatible')
        if int(quantity) > 0:
            items.append(dict(product_variant_id=pvid, store_product_id=spid, quantity=int(quantity),
                              unit_price_paise=None if price is None else int(price),
                              name=row.get('name') if isinstance(row.get('name'), str) else None))
    items.sort(key=lambda i: (i['product_variant_id'], i['store_product_id']))
    keys = [(i['product_variant_id'], i['store_product_id']) for i in items]
    if len(keys) != len(set(keys)):
        raise ProviderError('schema_incompatible')
    priced = all(i['unit_price_paise'] is not None for i in items)
    subtotal = sum(i['unit_price_paise'] * i['quantity'] for i in items) if priced else None
    # Fees and delivery charges are only known from Zepto at checkout; never estimated here.
    return dict(items=items, subtotal_paise=subtotal)


def cart_hash(cart):
    """Content hash binding an approval to exact cart lines and subtotal."""
    body = dict(items=[[i['product_variant_id'], i['store_product_id'], i['quantity'], i['unit_price_paise']]
                       for i in cart['items']], subtotal_paise=cart['subtotal_paise'])
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


class ZeptoCart:
    def __init__(self, connections, *, transport=None):
        self.connections, self.transport = connections, transport

    def device_id(self, connection_id):
        # update_cart requires deviceId; derive a stable, non-identifying key per connection.
        return 'scout-' + hashlib.sha256(('zepto-cart:' + connection_id).encode()).hexdigest()[:32]

    async def _session(self, owner):
        try:
            connection_id, token = await self.connections.credentials(owner)
        except ProviderError as error:
            if error.code == 'authentication_required':
                raise ProviderError('zepto_session_expired') from None
            raise
        return connection_id, MCPSession(token, self.transport)

    async def _call(self, session, enabled, name, arguments):
        if name not in CART_TOOLS:
            raise ProviderError('unsupported_capability')
        if name not in enabled:
            raise ProviderError('schema_incompatible')
        from jsonschema import ValidationError, validate
        try:
            validate(arguments, CONTRACT[name]['inputSchema'])
        except ValidationError:
            raise ProviderError('invalid_provider_arguments') from None
        return parse_cart(content_of(await session.rpc('tools/call', {'name': name, 'arguments': arguments})))

    async def _run(self, owner, steps):
        connection_id, session = await self._session(owner)
        try:
            async with session:
                enabled = enabled_tools(await session.tools())
                cart = None
                for name, arguments in steps(connection_id):
                    cart = await self._call(session, enabled, name, arguments)
                return cart
        except ProviderError as error:
            if error.code == 'authentication_required':
                raise ProviderError('zepto_session_expired') from None
            raise

    async def view(self, owner):
        return await self._run(owner, lambda _: [('view_cart', {})])

    async def update(self, owner, changes):
        """changes: [{product_variant_id, store_product_id, quantity}]; quantity 0 removes.

        update and the confirming view_cart run in one MCP session, because the
        cart may be keyed by transport session (unverified).
        """
        if not changes:
            raise ProviderError('invalid_provider_arguments')
        items = []
        for change in changes:
            quantity = change.get('quantity')
            if type(quantity) is not int or not 0 <= quantity <= MAX_LINE_QUANTITY:
                raise ProviderError('invalid_quantity')
            items.append({'productVariantId': change['product_variant_id'],
                          'storeProductId': change['store_product_id'], 'quantity': quantity})
        return await self._run(owner, lambda connection_id: [
            ('update_cart', {'deviceId': self.device_id(connection_id), 'cartItems': items, 'replaceCart': False}),
            ('view_cart', {})])

    async def add(self, owner, product_variant_id, store_product_id, quantity=1):
        if quantity < 1:
            raise ProviderError('invalid_quantity')
        return await self.update(owner, [dict(product_variant_id=product_variant_id,
                                              store_product_id=store_product_id, quantity=quantity)])

    async def remove(self, owner, product_variant_id, store_product_id):
        return await self.update(owner, [dict(product_variant_id=product_variant_id,
                                              store_product_id=store_product_id, quantity=0)])

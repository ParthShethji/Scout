"""Instamart as a ``CartProvider`` (marketplace.core.contracts), mirroring ``zepto_adapter``.

Same semantics as the Zepto adapter: ``owner`` is the Scout user id and ``connection_for(owner)`` (injected;
default identity) gives the connection id the existing Instamart code is keyed by. CartItem maps
``product_id`` -> spinId and ``variant_id`` -> skuId; amounts are integer paise (Instamart reports rupees).
``search`` reuses ``InstamartProvider`` with the connection's saved delivery address.

Instamart's ``update_cart`` REPLACES the whole cart (``items`` is the complete desired list, and must be
non-empty), unlike Zepto's upsert. ``set_items`` therefore reads ``get_cart``, builds the full desired list
(the user's own lines re-sent unchanged, Scout-managed lines set or dropped) and calls ``update_cart`` only if
that differs; if nothing at all would remain it calls ``clear_cart`` instead. The user's own lines are never
changed. ``view`` / ``content_hash`` cover Scout-managed lines only. The ``managed`` mapping (owner -> sku ids)
is in-memory by default; Lane I persists it. Quantities outside 1..20 and lines without a spin/sku go to
``Cart.missing``. Auth failures (401/403, expired or revoked token) become ``ProviderError('reconnect_required')``.

Race: get_cart and update_cart are not atomic; in the sub-second window between them a user's own edit
could be overwritten by the replace. Accepted for the hackathon (no re-read). A wanted sku the user already
has in their cart is reported in ``Cart.missing`` ("... (already in your cart)") and never adopted or changed.

Only get_cart / update_cart / clear_cart (plus search/addresses via InstamartProvider) are reachable; no order or
payment tool is ever called. The cart tool schemas are pinned in instamart_cart_tools.json (see the sibling README:
they were written from Swiggy's public docs, not yet pinned live). Pin with a login:
``INSTAMART_MCP_TOKEN=... python -m marketplace.commerce.instamart_cart --pin``.
"""
from __future__ import annotations

import json
from collections.abc import MutableMapping
from pathlib import Path

from commerce.discovery.contracts import ProductRequest
from commerce.discovery.providers import ProviderError as DiscoveryError
from marketplace.core.contracts import Cart, CartItem, ProviderError
from marketplace.instamart_connection import MCP
from marketplace.instamart_provider import InstamartProvider
from marketplace.zepto_cart import cart_hash
from marketplace.zepto_provider import MCPSession, money, schema_fingerprint

TOOLS_FILE = Path(__file__).with_name('instamart_cart_tools.json')
CONTRACT = {t['name']: t for t in json.loads(TOOLS_FILE.read_text())}
CART_TOOLS = frozenset({'get_cart', 'update_cart', 'clear_cart'})
ORDER_TOOLS = frozenset({'checkout', 'create_order', 'get_payment_options', 'get_orders', 'track_order',
                         'get_delivery_status', 'create_address', 'get_addresses_for_order'})
if set(CONTRACT) != CART_TOOLS:
    raise RuntimeError('instamart_cart_tools.json does not match the reviewed cart tool set')
MAX_LINE_QUANTITY = 20
_AUTH = {'authentication_required', 'instamart_session_expired'}


def _translate(error: DiscoveryError) -> ProviderError:
    if error.code in _AUTH:
        return ProviderError('reconnect_required')
    if error.code == 'schema_incompatible':
        return ProviderError('schema_incompatible')
    return ProviderError('unavailable', error.code)


def pinned(tool):
    return {k: tool[k] for k in ('name', 'inputSchema', 'outputSchema') if k in tool}


def enabled_tools(live_tools):
    """Cart tool names whose live schema exactly equals the pinned schema."""
    live = {t.get('name'): t for t in live_tools}
    return frozenset(name for name, tool in CONTRACT.items()
                     if name in live and schema_fingerprint([pinned(live[name])]) == schema_fingerprint([pinned(tool)]))


def content_of(result):
    """The ``data`` payload of a tool result (``{success, data}`` envelope; failures raise)."""
    if result.get('isError'):
        raise DiscoveryError('provider_request_failed')
    content = result.get('structuredContent')
    if not isinstance(content, dict):
        raise DiscoveryError('schema_incompatible')
    if 'success' in content:
        if content['success'] is not True:
            raise DiscoveryError('provider_request_failed')
        content = content.get('data')
        if not isinstance(content, dict):
            raise DiscoveryError('schema_incompatible')
    return content


def parse_cart(content):
    """{sku: dict(spin, sku, quantity, unit_price_paise|None, name)} for lines with quantity > 0."""
    rows = [] if content.get('cartAbsent') is True and 'items' not in content else content.get('items')
    if not isinstance(rows, list):
        raise DiscoveryError('schema_incompatible')
    lines = {}
    for row in rows:
        if not isinstance(row, dict):
            raise DiscoveryError('schema_incompatible')
        spin, sku, quantity = row.get('spinId'), row.get('skuId'), row.get('quantity')
        if not isinstance(spin, str) or not isinstance(sku, str) or not spin or not sku:
            raise DiscoveryError('schema_incompatible')
        try:
            bad_quantity = (isinstance(quantity, bool) or not isinstance(quantity, (int, float))
                            or quantity != int(quantity) or quantity < 0)
        except (ValueError, OverflowError):
            bad_quantity = True
        if bad_quantity:
            raise DiscoveryError('schema_incompatible')
        try:
            price = money(row.get('discountedFinalPrice'), 'INR')
        except Exception:
            raise DiscoveryError('schema_incompatible') from None
        if int(quantity) > 0:
            if sku in lines:
                raise DiscoveryError('schema_incompatible')
            lines[sku] = dict(spin=spin, sku=sku, quantity=int(quantity), unit_price_paise=price,
                              name=row.get('itemName') if isinstance(row.get('itemName'), str) else None)
    return lines


class InstamartCartProvider:
    name = 'instamart'

    def __init__(self, connections, *, transport=None, connection_for=None, provider=None,
                 managed: MutableMapping[str, set[str]] | None = None):
        self.connections, self.transport = connections, transport
        self.connection_for = connection_for or (lambda owner: owner)
        self.provider = provider or InstamartProvider(connections, transport=transport)
        self.managed = {} if managed is None else managed

    # --- MCP plumbing -------------------------------------------------------------------------
    async def _run(self, cid, steps):
        """steps(call) -> result; ``call(name, args)`` validates against the pinned schema and returns data."""
        _, token = await self.connections.credentials(cid)
        async with MCPSession(token, self.transport, endpoint=MCP) as session:
            enabled = enabled_tools(await session.tools())

            async def call(name, arguments):
                if name not in CART_TOOLS:
                    raise DiscoveryError('unsupported_capability')
                if name not in enabled:
                    raise DiscoveryError('schema_incompatible')
                from jsonschema import ValidationError, validate
                try:
                    validate(arguments, CONTRACT[name]['inputSchema'])
                except ValidationError:
                    raise DiscoveryError('invalid_provider_arguments') from None
                return content_of(await session.rpc('tools/call', {'name': name, 'arguments': arguments}))
            return await steps(call)

    # --- CartProvider -------------------------------------------------------------------------
    async def search(self, owner: str, phrase: str, limit: int = 10) -> list[CartItem]:
        cid = self.connection_for(owner)
        try:
            delivery = (self.connections.record(cid) or {}).get('delivery')
            if not delivery:
                raise DiscoveryError('delivery_address_required')
            offers = await self.provider.search(cid, ProductRequest(text=phrase, quantity=1, location=delivery['city']))
        except DiscoveryError as error:
            raise _translate(error) from None
        items = []
        for offer in offers:
            if offer.unit_price_paise is None or not offer.variant_id or not offer.product_id:
                continue
            items.append(CartItem(provider=self.name, product_id=offer.product_id, variant_id=offer.variant_id,
                                  title=offer.title, unit_price_paise=offer.unit_price_paise, quantity=1,
                                  merchant='Instamart'))
            if len(items) >= limit:
                break
        return items

    async def set_items(self, owner: str, items: list[CartItem]) -> Cart:
        cid = self.connection_for(owner)
        wanted, titles, missing = {}, {}, []
        for item in items:
            if (not item.variant_id or not item.product_id or type(item.quantity) is not int
                    or not 1 <= item.quantity <= MAX_LINE_QUANTITY):
                missing.append(item.title)
                continue
            spin, qty = wanted.get(item.variant_id, (item.product_id, 0))
            wanted[item.variant_id] = (spin, qty + item.quantity)
            titles[item.variant_id] = item.title
        over = {sku for sku, (_, q) in wanted.items() if q > MAX_LINE_QUANTITY}
        missing += [i.title for i in items if i.variant_id in over]
        wanted = {sku: v for sku, v in wanted.items() if sku not in over}
        mine = self.managed.get(owner, set())

        async def steps(call):
            have = parse_cart(await call('get_cart', {}))
            for sku in [k for k in wanted if k in have and k not in mine]:
                # The user already has this sku: never adopt or change it.
                missing.append(titles[sku] + ' (already in your cart)')
                del wanted[sku]
            # Record the intended managed set before the write, so a failed post-read can't orphan our lines.
            self.managed[owner] = mine | set(wanted)
            desired = {sku: (line['spin'], line['quantity']) for sku, line in have.items() if sku not in mine}
            desired.update(wanted)
            if desired != {sku: (line['spin'], line['quantity']) for sku, line in have.items()}:
                if desired:
                    address = (self.connections.record(cid) or {}).get('delivery', {}).get('address_id')
                    if not address:
                        raise DiscoveryError('delivery_address_required')
                    await call('update_cart', dict(selectedAddressId=address, items=[
                        dict(spinId=spin, skuId=sku, quantity=q) for sku, (spin, q) in sorted(desired.items())]))
                else:
                    await call('clear_cart', {})
                return parse_cart(await call('get_cart', {}))
            return have
        try:
            lines = await self._run(cid, steps)
            self.managed[owner] = set(wanted)
        except DiscoveryError as error:
            if error.code == 'provider_request_failed' and wanted:
                raise ProviderError('unavailable', 'a product could not be carted: ' +
                                    ', '.join(sorted(titles[k] for k in wanted))) from None
            raise _translate(error) from None
        return self._cart(owner, lines, missing)

    async def view(self, owner: str) -> Cart:
        async def steps(call):
            return parse_cart(await call('get_cart', {}))
        try:
            lines = await self._run(self.connection_for(owner), steps)
        except DiscoveryError as error:
            raise _translate(error) from None
        return self._cart(owner, lines, [])

    def _cart(self, owner, lines, missing) -> Cart:
        mine = self.managed.get(owner, set())
        rows = sorted((l for sku, l in lines.items() if sku in mine), key=lambda l: (l['sku'], l['spin']))
        if any(l['unit_price_paise'] is None for l in rows):
            raise ProviderError('schema_incompatible', 'cart line without a price')
        raw = dict(items=[dict(product_variant_id=l['sku'], store_product_id=l['spin'], quantity=l['quantity'],
                               unit_price_paise=l['unit_price_paise']) for l in rows],
                   subtotal_paise=sum(l['unit_price_paise'] * l['quantity'] for l in rows))
        items = [CartItem(provider=self.name, product_id=l['spin'], variant_id=l['sku'], quantity=l['quantity'],
                          title=l['name'] or l['sku'], unit_price_paise=l['unit_price_paise'], merchant='Instamart')
                 for l in rows]
        return Cart(provider=self.name, items=items, subtotal_paise=raw['subtotal_paise'],
                    content_hash=cart_hash(raw), missing=missing)


async def pin(token, transport=None, path=TOOLS_FILE):
    """Write the live schemas of the cart tools (never order tools) to ``path``."""
    async with MCPSession(token, transport, endpoint=MCP) as session:
        live = {t['name']: t for t in await session.tools()}
    absent = sorted(CART_TOOLS - set(live))
    if absent:
        raise SystemExit('live tools/list lacks: ' + ', '.join(absent))
    tools = [pinned(live[name]) for name in ('get_cart', 'update_cart', 'clear_cart')]
    Path(path).write_text(json.dumps(tools, indent=2) + '\n')
    Path(path).with_suffix('.README').unlink(missing_ok=True)  # the not-pinned notice no longer applies
    return tools


if __name__ == '__main__':
    import asyncio
    import os
    import sys
    if '--pin' not in sys.argv or not os.environ.get('INSTAMART_MCP_TOKEN'):
        raise SystemExit('usage: INSTAMART_MCP_TOKEN=<access token> python -m marketplace.commerce.instamart_cart --pin')
    print('pinned', [t['name'] for t in asyncio.run(pin(os.environ['INSTAMART_MCP_TOKEN']))])

"""Zepto as a ``CartProvider`` (marketplace.core.contracts), wrapping the reviewed cart code.

``owner`` is the Scout user id. The existing Zepto code keys connections by an owner string, so
``connection_for(owner) -> connection_id`` is injected (Lane A will supply it from
``connections_for(user_id)``); the default is the identity. The connection id is what the
underlying search/cart code receives.

CartItem mapping: ``product_id`` is Zepto's storeProductId and ``variant_id`` its
productVariantId (the two keys update_cart needs); amounts are integer paise. ``search`` uses the
connection's saved delivery city. ``set_items`` upserts the listed items and zeroes only lines that
Scout itself set earlier for this owner and no longer lists (``set_items([])`` clears just those).
Lines the user added themselves are never changed. ``view`` returns only Scout-managed lines and
``content_hash`` covers only them; a cart that also holds the user's own lines is safe because the
real-order task refuses an order whose Zepto preview total differs from the approved total.
Managed variant ids per owner live in the injected ``managed`` mapping (default: in-memory; Lane I
persists this). Items that cannot be carted are reported in ``Cart.missing`` rather than sent. Only view_cart/update_cart/search tools are reachable here: no
order or payment tool is ever called. Auth failures (401, expired or revoked token) become
``ProviderError('reconnect_required')``.
"""
from __future__ import annotations

from collections.abc import MutableMapping

from commerce.discovery.contracts import ProductRequest
from commerce.discovery.providers import ProviderError as DiscoveryError
from marketplace.core.contracts import Cart, CartItem, ProviderError
from marketplace.zepto_cart import MAX_LINE_QUANTITY, ZeptoCart, cart_hash
from marketplace.zepto_party import CartSearchProvider

_AUTH = {'authentication_required', 'zepto_session_expired'}
_SCHEMA = {'schema_incompatible'}


def _translate(error: DiscoveryError) -> ProviderError:
    if error.code in _AUTH:
        return ProviderError('reconnect_required')
    if error.code in _SCHEMA:
        return ProviderError('schema_incompatible')
    return ProviderError('unavailable', error.code)


class ZeptoCartProvider:
    name = 'zepto'

    def __init__(self, connections, *, transport=None, connection_for=None, provider=None, cart=None,
                 managed: MutableMapping[str, set[str]] | None = None):
        self.managed = {} if managed is None else managed
        self.connections = connections
        self.connection_for = connection_for or (lambda owner: owner)
        self.provider = provider or CartSearchProvider(connections, transport=transport)
        self.cart = cart or ZeptoCart(connections, transport=transport)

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
            store_id = offer.attributes.get('store_product_id')
            if offer.unit_price_paise is None or not offer.variant_id or not store_id:
                continue
            items.append(CartItem(provider=self.name, product_id=store_id, variant_id=offer.variant_id,
                                  title=offer.title, unit_price_paise=offer.unit_price_paise, quantity=1,
                                  merchant='Zepto'))
            if len(items) >= limit:
                break
        return items

    async def set_items(self, owner: str, items: list[CartItem]) -> Cart:
        cid = self.connection_for(owner)
        wanted, missing = {}, []
        for item in items:
            if (not item.variant_id or not item.product_id or type(item.quantity) is not int
                    or not 1 <= item.quantity <= MAX_LINE_QUANTITY):
                missing.append(item.title)
                continue
            key = (item.variant_id, item.product_id)
            wanted[key] = wanted.get(key, 0) + item.quantity
        if any(q > MAX_LINE_QUANTITY for q in wanted.values()):
            over = {k for k, q in wanted.items() if q > MAX_LINE_QUANTITY}
            missing += [i.title for i in items if (i.variant_id, i.product_id) in over]
            wanted = {k: q for k, q in wanted.items() if k not in over}
        titles = {(i.variant_id, i.product_id): i.title for i in items}
        try:
            current = await self.cart.view(cid)
            have = {(i['product_variant_id'], i['store_product_id']): i['quantity'] for i in current['items']}
            mine = self.managed.get(owner, set())
            for key in [k for k in wanted if k in have and k[0] not in mine]:
                # The user already has this line: never adopt or change it.
                missing.append(titles[key] + ' (already in your cart)')
                del wanted[key]
            # Record the intended managed set before the write, so a failed post-read can't orphan our lines.
            self.managed[owner] = mine | {pv for pv, _ in wanted}
            changes = [dict(product_variant_id=pv, store_product_id=sp, quantity=q) for (pv, sp), q in wanted.items()
                       if have.get((pv, sp)) != q]
            changes += [dict(product_variant_id=pv, store_product_id=sp, quantity=0)
                        for (pv, sp) in have if pv in mine and (pv, sp) not in wanted]
            raw = await self.cart.update(cid, changes) if changes else current
            self.managed[owner] = {pv for pv, _ in wanted}
        except DiscoveryError as error:
            if error.code == 'provider_request_failed' and wanted:
                raise ProviderError('unavailable', 'a product could not be carted: ' +
                                    ', '.join(sorted(titles[k] for k in wanted))) from None
            raise _translate(error) from None
        return self._cart(owner, raw, missing)

    async def view(self, owner: str) -> Cart:
        try:
            raw = await self.cart.view(self.connection_for(owner))
        except DiscoveryError as error:
            raise _translate(error) from None
        return self._cart(owner, raw, [])

    def _cart(self, owner, raw, missing) -> Cart:
        mine = self.managed.get(owner, set())
        lines = [i for i in raw['items'] if i['product_variant_id'] in mine]
        if any(i['unit_price_paise'] is None for i in lines):
            raise ProviderError('schema_incompatible', 'cart line without a price')
        raw = dict(items=lines, subtotal_paise=sum(i['unit_price_paise'] * i['quantity'] for i in lines))
        items = [CartItem(provider=self.name, product_id=i['store_product_id'], variant_id=i['product_variant_id'],
                          title=i['name'] or i['product_variant_id'], unit_price_paise=i['unit_price_paise'],
                          quantity=i['quantity'], merchant='Zepto') for i in raw['items']]
        return Cart(provider=self.name, items=items, subtotal_paise=raw['subtotal_paise'],
                    content_hash=cart_hash(raw), missing=missing)

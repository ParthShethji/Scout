"""Fill the owner's Zepto cart from party-planner quick-commerce lines.

Planner line shape: {line_id, kind, source_tier: 'quick_commerce', quantity,
items, budget_share_paise}. ``items`` are search phrases, either plain strings
(``quantity`` then applies to each) or ``{phrase, quantity}`` with a per-item
quantity, so one planner line keeps its whole budget share. Each phrase is
searched through the reviewed live Zepto provider; the pick is the most
relevant of the top results within an even share of the line's remaining
budget, else the cheapest that still fits. The line budget is private: only
the phrase, quantity and delivery city reach Zepto.

All picks go into one update_cart (replaceCart false), and the confirming
view_cart is the summary. No order or payment tool is reachable from here.
"""
from __future__ import annotations

from commerce.discovery.contracts import ProductRequest
from commerce.discovery.providers import ProviderError
from marketplace.zepto_cart import MAX_LINE_QUANTITY, ZeptoCart, cart_hash
from marketplace.zepto_live import LiveZeptoProvider

TIER = 'quick_commerce'
CANDIDATES_PER_PHRASE = 5
FEES_NOTE = 'Delivery and handling fees are shown by Zepto at checkout; view_cart does not report them.'


class CartSearchProvider(LiveZeptoProvider):
    """Reviewed live search whose offers also keep storeProductId, which update_cart needs."""

    def normalize(self, row, request, connection_id):
        offer = super().normalize(row, request, connection_id)
        store_product_id = row.get('storeProductId')
        if isinstance(store_product_id, str) and store_product_id:
            offer.attributes = {**offer.attributes, 'store_product_id': store_product_id}
        return offer


def _valid_quantity(quantity):
    return type(quantity) is int and 1 <= quantity <= MAX_LINE_QUANTITY


def line_items(line):
    """[(phrase, quantity)] from plain phrases (line quantity) or {phrase, quantity} items."""
    return [(i.strip(), line['quantity']) if isinstance(i, str) else (i['phrase'].strip(), i['quantity'])
            for i in line['items']]


def line_error(line):
    if not isinstance(line.get('line_id'), str) or not line['line_id']:
        return 'invalid_line_id'
    quantity, budget, items = line.get('quantity'), line.get('budget_share_paise'), line.get('items')
    if not isinstance(items, list) or not items:
        return 'invalid_items'
    plain = [i for i in items if isinstance(i, str)]
    if plain and not _valid_quantity(quantity):  # the line quantity applies to plain phrases
        return 'invalid_quantity'
    if type(budget) is not int or budget <= 0:
        return 'invalid_budget'
    for item in items:
        if isinstance(item, str):
            if not item.strip():
                return 'invalid_items'
        elif not (isinstance(item, dict) and isinstance(item.get('phrase'), str) and item['phrase'].strip()):
            return 'invalid_items'
        elif not _valid_quantity(item.get('quantity')):
            return 'invalid_quantity'
    return None


def cartable(offer, quantity):
    return (offer.unit_price_paise is not None and offer.variant_id and offer.attributes.get('store_product_id')
            and (offer.available_quantity is None or offer.available_quantity >= quantity))


def choose(offers, quantity, remaining, phrases_left):
    """Most relevant within a fair share of the remaining budget, else cheapest that fits."""
    eligible = [o for o in offers[:CANDIDATES_PER_PHRASE] if cartable(o, quantity)]
    if not eligible:
        return None, 'no_match'
    share = remaining // phrases_left
    fair = [o for o in eligible if o.unit_price_paise * quantity <= share]
    if fair:
        return fair[0], None
    fits = [o for o in eligible if o.unit_price_paise * quantity <= remaining]
    if fits:
        return min(fits, key=lambda o: o.unit_price_paise), None
    return None, 'over_budget'


class ZeptoPartyCart:
    def __init__(self, connections, *, transport=None, provider=None, cart=None):
        self.connections = connections
        self.provider = provider or CartSearchProvider(connections, transport=transport)
        self.cart = cart or ZeptoCart(connections, transport=transport)

    async def _search(self, owner, phrase, quantity, city):
        try:
            return await self.provider.search(owner, ProductRequest(text=phrase, quantity=quantity, location=city))
        except ProviderError as error:
            if error.code == 'authentication_required':
                raise ProviderError('zepto_session_expired') from None
            raise

    async def fill(self, owner, lines):
        delivery = (self.connections.record(owner) or {}).get('delivery')
        if not delivery:
            raise ProviderError('delivery_address_required')
        planned, skipped, quantities = [], [], {}
        for line in lines:
            if line.get('source_tier') != TIER:
                skipped.append(dict(line_id=line.get('line_id'), reason='not_quick_commerce'))
                continue
            if error := line_error(line):
                skipped.append(dict(line_id=line.get('line_id'), reason=error))
                continue
            remaining, items = line['budget_share_paise'], line_items(line)
            picks, misses = [], []
            for index, (phrase, quantity) in enumerate(items):
                offers = await self._search(owner, phrase, quantity, delivery['city'])
                offer, reason = choose(offers, quantity, remaining, len(items) - index)
                key = offer and (offer.variant_id, offer.attributes['store_product_id'])
                found = None
                if offer and quantities.get(key, 0) + quantity > MAX_LINE_QUANTITY:
                    offer, reason, found = None, 'quantity_limit', offer
                elif reason == 'over_budget':  # cheapest cartable product, so the owner can add it anyway
                    found = min((o for o in offers[:CANDIDATES_PER_PHRASE] if cartable(o, quantity)),
                                key=lambda o: o.unit_price_paise)
                if offer is None:
                    miss = dict(phrase=phrase, reason=reason)
                    if found is not None:
                        miss.update(product_variant_id=found.variant_id,
                                    store_product_id=found.attributes['store_product_id'], title=found.title,
                                    quantity=quantity, unit_price_paise=found.unit_price_paise)
                    misses.append(miss)
                    continue
                remaining -= offer.unit_price_paise * quantity
                quantities[key] = quantities.get(key, 0) + quantity
                picks.append(dict(phrase=phrase, product_variant_id=key[0], store_product_id=key[1],
                                  title=offer.title, quantity=quantity, search_price_paise=offer.unit_price_paise))
            planned.append(dict(line_id=line['line_id'], kind=line.get('kind'),
                                budget_share_paise=line['budget_share_paise'], picks=picks, misses=misses))
        if quantities:
            cart = await self.cart.update(owner, [dict(product_variant_id=pv, store_product_id=sp, quantity=q)
                                                  for (pv, sp), q in quantities.items()])
        else:
            cart = await self.cart.view(owner)
        return summarize(cart, planned, skipped, quantities)


def summarize(cart, planned, skipped, quantities):
    """Cart summary for the approval card, priced from the live cart (not from search)."""
    live = {(i['product_variant_id'], i['store_product_id']): i for i in cart['items']}
    for line in planned:
        total = 0
        for pick in line['picks']:
            item = live.get((pick['product_variant_id'], pick['store_product_id']))
            pick['in_cart'] = item is not None
            pick['unit_price_paise'] = item and item['unit_price_paise']
            if total is not None and item and item['unit_price_paise'] is not None:
                total += item['unit_price_paise'] * pick['quantity']
            else:
                total = None
        line['planned_paise'] = total
        line['within_budget'] = total is not None and total <= line['budget_share_paise']
    return dict(provider_id='zepto', mode='cart_only', lines=planned, skipped_lines=skipped,
                items=cart['items'], subtotal_paise=cart['subtotal_paise'], fees_paise=None, fees_note=FEES_NOTE,
                unplanned_items=[i for key, i in live.items() if key not in quantities],
                cart_hash=cart_hash(cart))


async def fill_party_cart(owner, lines, *, connections, transport=None):
    return await ZeptoPartyCart(connections, transport=transport).fill(owner, lines)

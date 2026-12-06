"""In-process fake Zepto store: the MCP HTTP double used by tests, also served to the app.

``SCOUT_ZEPTO_FAKE=1`` makes the task workspace (marketplace.tasks) talk to this store
instead of a buyer's real Zepto connection. It speaks the reviewed MCP tool contract over an
``httpx.MockTransport``, so the real provider, cart and order-gate code paths run unchanged;
only the network is replaced. The UI labels it "Demo store". Every tools/call is recorded.

Order and payment tools only ever reach this double, never a live server.
"""
from __future__ import annotations

import copy
import json
import os
import threading

import httpx

from marketplace.zepto_cart import CONTRACT
from marketplace.zepto_live import REVIEWED

FAKE_ENV = 'SCOUT_ZEPTO_FAKE'
STORE_LABEL = 'Demo store'

CATALOG = {('pv-balloons', 'sp-balloons'): ('Party Balloons', 9900), ('pv-candles', 'sp-candles'): ('Candles', 4500),
           ('pv-balloons-xl', 'sp-balloons-xl'): ('Metallic Balloons 50 pack', 39900),
           ('pv-banner', 'sp-banner'): ('Happy Birthday Banner', 19900),
           ('pv-banner-led', 'sp-banner-led'): ('LED Birthday Banner', 89900),
           ('pv-poppers', 'sp-poppers'): ('Party Poppers 5 pack', 24900),
           # Snacks and drinks for the planner's default phrases (party_planner.build_plan).
           ('pv-chips', 'sp-chips'): ('Salted Chips Party Pack 200 g', 9900),
           ('pv-chips-mega', 'sp-chips-mega'): ('Assorted Chips Mega Party Box', 59900),
           ('pv-namkeen', 'sp-namkeen'): ('Aloo Bhujia Namkeen 400 g', 11000),
           ('pv-mixture', 'sp-mixture'): ('Classic Mixture Namkeen 1 kg', 26500),
           ('pv-cola', 'sp-cola'): ('Cola Soft Drink 2.25 l', 9900),
           ('pv-orange', 'sp-orange'): ('Orange Soft Drink 2.25 l', 9500)}
# search phrase -> product keys in relevance order (prices come from the live catalog).
SEARCH = {'balloons': [('pv-balloons-xl', 'sp-balloons-xl'), ('pv-balloons', 'sp-balloons')],
          'birthday banner': [('pv-banner-led', 'sp-banner-led'), ('pv-banner', 'sp-banner')],
          'banner': [('pv-banner', 'sp-banner'), ('pv-banner-led', 'sp-banner-led')],
          'candles': [('pv-candles', 'sp-candles')], 'party poppers': [('pv-poppers', 'sp-poppers')],
          'chips party pack': [('pv-chips-mega', 'sp-chips-mega'), ('pv-chips', 'sp-chips')],
          'namkeen': [('pv-namkeen', 'sp-namkeen'), ('pv-mixture', 'sp-mixture')],
          # Planner phrases (party_planner tunes these for live Zepto); same products as the bare words.
          'happy birthday banner': [('pv-banner', 'sp-banner'), ('pv-banner-led', 'sp-banner-led')],
          'happy anniversary banner': [('pv-banner', 'sp-banner'), ('pv-banner-led', 'sp-banner-led')],
          'party banner': [('pv-banner', 'sp-banner'), ('pv-banner-led', 'sp-banner-led')],
          'birthday candles': [('pv-candles', 'sp-candles')],
          'potato chips': [('pv-chips-mega', 'sp-chips-mega'), ('pv-chips', 'sp-chips')],
          'soft drinks 2.25 l': [('pv-cola', 'sp-cola'), ('pv-orange', 'sp-orange')]}


class UnknownProduct(Exception):
    pass


class ZeptoDouble:
    def __init__(self):
        self.calls, self.cart = [], {}
        self.catalog, self.search, self.stock = dict(CATALOG), dict(SEARCH), {}
        self.expired = False
        self.drift = set()
        self.order_id = 'order-fixture-1'

    def tools(self):
        tools = copy.deepcopy(REVIEWED + list(CONTRACT.values()))
        for tool in tools:
            if tool['name'] in self.drift:
                tool['inputSchema']['properties']['unexpected'] = {'type': 'string'}
        return tools

    def cart_content(self):
        return {'items': [dict(productVariantId=pv, storeProductId=sp, quantity=q, name=self.catalog[(pv, sp)][0],
                                   price=self.catalog[(pv, sp)][1]) for (pv, sp), q in sorted(self.cart.items())]}

    def search_content(self, query):
        rows = [dict(id='id-' + pv, productVariantId=pv, storeProductId=sp, name=self.catalog[(pv, sp)][0],
                     price=self.catalog[(pv, sp)][1], availableQuantity=self.stock.get(pv, 10), packSize='1 unit')
                for pv, sp in self.search.get(query, [])]
        return {'products': rows, 'query': query, 'totalCount': len(rows)}

    def tool(self, name, arguments):
        self.calls.append({'name': name, 'arguments': arguments})
        if name == 'select_saved_address':
            return {'success': True, 'storeId': 'test-store',
                    'address': {'id': arguments['addressId'], 'label': 'Home', 'addressLocality': 'Bengaluru'}}
        if name == 'search_products':
            return self.search_content(arguments['query'])
        if name == 'view_cart':
            return self.cart_content()
        if name == 'update_cart':
            if any((i['productVariantId'], i['storeProductId']) not in self.catalog for i in arguments['cartItems']):
                raise UnknownProduct()
            if arguments.get('replaceCart'):
                self.cart = {}
            for item in arguments['cartItems']:
                key = (item['productVariantId'], item['storeProductId'])
                if item['quantity'] == 0:
                    self.cart.pop(key, None)
                else:
                    self.cart[key] = item['quantity']
            return self.cart_content()
        if name == 'get_payment_methods':
            return {'methods': [{'type': 'UPI_RESERVE_PAY', 'available': True}]}
        if name in {'create_order', 'create_upi_reserve_pay_order'}:
            if not arguments.get('confirmOrder'):
                return {'preview': True}
            self.cart = {}
            return {'orderId': self.order_id}
        if name in {'check_payment_status', 'get_order_detail'}:
            return {'orderId': arguments['orderId'], 'status': 'PENDING'}
        raise AssertionError('Unreviewed tool ' + name)

    def transport(self):
        def handle(request):
            if self.expired:
                return httpx.Response(401)
            data = json.loads(request.content)
            method = data['method']
            if method == 'notifications/initialized':
                return httpx.Response(202)
            if method == 'initialize':
                result = {'protocolVersion': '2025-06-18'}
            elif method == 'tools/list':
                result = {'tools': self.tools()}
            elif method == 'tools/call':
                try:
                    content = self.tool(data['params']['name'], data['params']['arguments'])
                except UnknownProduct:  # Zepto reports a tool error for products it does not sell
                    return httpx.Response(200, json={'jsonrpc': '2.0', 'id': data['id'],
                                                     'result': {'isError': True, 'content': []}})
                result = {'structuredContent': content}
            else:
                raise AssertionError(method)
            return httpx.Response(200, json={'jsonrpc': '2.0', 'id': data['id'], 'result': result},
                                  headers={'mcp-session-id': 'test-session'})
        return httpx.MockTransport(handle)

    def names(self):
        return [c['name'] for c in self.calls]


def fake_enabled(env=None) -> bool:
    env = os.environ if env is None else env
    return env.get(FAKE_ENV) == '1'


class FakeZeptoConnections:
    """Connection store for the fake: every owner is connected, with a saved delivery address label only."""

    def __init__(self, city='Bengaluru'):
        self.city = city

    def record(self, owner):
        return {'connection_id': 'demo-store', 'status': 'reviewed',
                'delivery': {'address_id': 'demo-home', 'label': 'Home', 'city': self.city, 'version': 'v1'}}

    async def credentials(self, owner):
        return 'demo-store', 'demo-store-token'


class FakeZeptoStore:
    """One fake Zepto account (cart) per owner, like a real account; kept for the process lifetime."""

    def __init__(self):
        self._doubles: dict[str, ZeptoDouble] = {}
        self._lock = threading.Lock()

    def double(self, owner) -> ZeptoDouble:
        with self._lock:
            return self._doubles.setdefault(owner, ZeptoDouble())

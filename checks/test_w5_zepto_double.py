"""In-memory Zepto MCP double for W5 cart/order tests. Records every tools/call.

Order and payment tools only ever reach this double, never a live server.
"""
import copy
import json

import httpx

from marketplace.zepto_cart import CONTRACT
from marketplace.zepto_live import REVIEWED

CATALOG = {('pv-balloons', 'sp-balloons'): ('Party Balloons', 9900), ('pv-candles', 'sp-candles'): ('Candles', 4500)}


class ZeptoDouble:
    def __init__(self):
        self.calls, self.cart = [], {}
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
        return {'cartItems': [dict(productVariantId=pv, storeProductId=sp, quantity=q, name=CATALOG[(pv, sp)][0],
                                   price=CATALOG[(pv, sp)][1]) for (pv, sp), q in sorted(self.cart.items())]}

    def tool(self, name, arguments):
        self.calls.append({'name': name, 'arguments': arguments})
        if name == 'view_cart':
            return self.cart_content()
        if name == 'update_cart':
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
                result = {'structuredContent': self.tool(data['params']['name'], data['params']['arguments'])}
            else:
                raise AssertionError(method)
            return httpx.Response(200, json={'jsonrpc': '2.0', 'id': data['id'], 'result': result},
                                  headers={'mcp-session-id': 'test-session'})
        return httpx.MockTransport(handle)

    def names(self):
        return [c['name'] for c in self.calls]

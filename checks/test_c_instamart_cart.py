"""C2: Instamart CartProvider adapter, against an in-process Instamart MCP double (no network)."""
import asyncio
import json

import httpx
import pytest

pytest.importorskip('cryptography')

from checks.test_instamart import login, setup as instamart_setup
from marketplace.commerce import instamart_cart
from marketplace.commerce.instamart_cart import InstamartCartProvider, ORDER_TOOLS
from marketplace.core.contracts import CartItem, ProviderError
from marketplace.instamart_provider import REVIEWED
from marketplace.zepto_cart import cart_hash

CATALOG = {'sku': ('spin', 'Milk 500 ml', 27.5), 'bundle-sku': ('bundle', 'Milk 500 ml x 2', 54),
           'own-sku': ('own-spin', 'Eggs', 80)}


class Double:
    def __init__(self):
        self.cart = {}  # sku -> quantity
        self.calls, self.expired, self.tools = [], False, list(REVIEWED) + list(instamart_cart.CONTRACT.values())
        self.null_price = False

    def names(self):
        return [c['name'] for c in self.calls]

    def data(self):
        items = [dict(spinId=CATALOG[s][0], skuId=s, itemName=CATALOG[s][1], quantity=q,
                      discountedFinalPrice=None if self.null_price else CATALOG[s][2], isInStockAndAvailable=True)
                 for s, q in self.cart.items()]
        return dict(items=items, cartTotalAmount='0', billBreakdown=dict(lineItems=[], toPay=dict(label='x', value='0')),
                    **({} if items else dict(cartAbsent=True)))

    def handler(self, request):
        if self.expired:
            return httpx.Response(401)
        data = json.loads(request.content)
        if data['method'] == 'initialize':
            result = {'protocolVersion': '2025-06-18'}
        elif data['method'] == 'notifications/initialized':
            return httpx.Response(202)
        elif data['method'] == 'tools/list':
            result = {'tools': self.tools}
        else:
            params = data['params']
            self.calls.append(params)
            name, args = params['name'], params['arguments']
            if name == 'search_products':
                product = {'variations': [
                    {'spinId': 'spin', 'skuId': 'sku', 'displayName': 'Milk', 'quantityDescription': '500 ml',
                     'price': {'offerPrice': 27.5}, 'isInStockAndAvailable': True, 'maxQuantity': 5},
                    {'spinId': 'bundle', 'skuId': 'bundle-sku', 'displayName': 'Milk', 'quantityDescription': '500 ml x 2',
                     'price': {'offerPrice': 54}, 'isInStockAndAvailable': True, 'maxQuantity': 2}]}
                body = {'products': [product]}
            elif name == 'get_cart':
                body = {'success': True, 'data': self.data()}
            elif name == 'update_cart':
                assert args['selectedAddressId'] == 'home'
                self.cart = {i['skuId']: i['quantity'] for i in args['items']}
                body = {'success': True, 'data': self.data()}
            elif name == 'clear_cart':
                self.cart = {}
                body = {'success': True, 'data': self.data()}
            else:
                raise AssertionError('Unreviewed tool called: ' + name)
            result = {'structuredContent': body}
        return httpx.Response(200, json={'jsonrpc': '2.0', 'id': data['id'], 'result': result})


def setup():
    repo, conn, _, _, _ = instamart_setup()
    asyncio.run(login(conn))
    repo.mutate('alice', lambda b: b['provider_connections']['instamart'].update(
        delivery=dict(address_id='home', label='Home', city='Bengaluru', version='v1')))
    double = Double()
    provider = InstamartCartProvider(conn, transport=httpx.MockTransport(double.handler), connection_for=lambda user: 'alice')
    return repo, conn, double, provider


def run(coro):
    return asyncio.run(coro)


def test_search_and_set_items():
    repo, conn, double, provider = setup()
    found = run(provider.search('user-1', 'milk'))
    assert found[0] == CartItem(provider='instamart', product_id='spin', variant_id='sku', title='Milk · 500 ml',
                                unit_price_paise=2750, quantity=1, merchant='Instamart')
    assert len(found) == 2 and len(run(provider.search('user-1', 'milk', limit=1))) == 1
    double.cart = {'own-sku': 3}  # the user's own line
    bad = found[1].model_copy(update={'quantity': 99})
    result = run(provider.set_items('user-1', [found[0].model_copy(update={'quantity': 2}), bad]))
    # update_cart replaces the whole cart, so the user's own line is re-sent unchanged.
    assert double.cart == {'own-sku': 3, 'sku': 2}
    assert [i.variant_id for i in result.items] == ['sku'] and result.subtotal_paise == 5500
    assert result.missing == [bad.title]
    viewed = run(provider.view('user-1'))
    assert viewed == result.model_copy(update={'missing': []})
    raw = dict(items=[dict(product_variant_id='sku', store_product_id='spin', quantity=2, unit_price_paise=2750)],
               subtotal_paise=5500)
    assert viewed.content_hash == cart_hash(raw)
    # Re-running is a no-op; unlisted managed lines are removed; user's line stays.
    updates = double.names().count('update_cart')
    run(provider.set_items('user-1', [found[0].model_copy(update={'quantity': 2})]))
    assert double.names().count('update_cart') == updates
    run(provider.set_items('user-1', [found[1]]))
    assert double.cart == {'own-sku': 3, 'bundle-sku': 1}


def test_set_items_empty_clears_only_managed_lines():
    repo, conn, double, provider = setup()
    item = run(provider.search('user-1', 'milk'))[0]
    run(provider.set_items('user-1', [item]))
    double.cart['own-sku'] = 3
    result = run(provider.set_items('user-1', []))
    assert result.items == [] and result.subtotal_paise == 0 and double.cart == {'own-sku': 3}
    assert 'clear_cart' not in double.names()
    double.cart = {}
    run(provider.set_items('user-1', [item]))
    run(provider.set_items('user-1', []))
    assert double.cart == {} and 'clear_cart' in double.names()


def test_schema_drift_refused():
    repo, conn, double, provider = setup()
    item = run(provider.search('user-1', 'milk'))[0]
    drifted = json.loads(json.dumps(instamart_cart.CONTRACT['update_cart']))
    drifted['inputSchema']['properties']['items']['items']['properties']['extra'] = {'type': 'string'}
    double.tools = list(REVIEWED) + [instamart_cart.CONTRACT['get_cart'], drifted, instamart_cart.CONTRACT['clear_cart']]
    with pytest.raises(ProviderError) as caught:
        run(provider.set_items('user-1', [item]))
    assert caught.value.code == 'schema_incompatible'
    assert 'update_cart' not in double.names()
    assert run(provider.view('user-1')).items == []  # view uses a different tool and still works


def test_order_tools_never_called():
    repo, conn, double, provider = setup()
    item = run(provider.search('user-1', 'milk'))[0]
    run(provider.set_items('user-1', [item]))
    run(provider.view('user-1'))
    run(provider.set_items('user-1', []))
    assert double.names() and not ORDER_TOOLS & set(double.names())
    assert not ORDER_TOOLS & set(instamart_cart.CONTRACT)
    assert set(instamart_cart.CONTRACT) == {'get_cart', 'update_cart', 'clear_cart'}


def test_expired_token_marks_only_that_provider():
    repo, conn, double, provider = setup()
    double.expired = True
    for call in (provider.search('user-1', 'milk'), provider.view('user-1'), provider.set_items('user-1', [])):
        with pytest.raises(ProviderError) as caught:
            run(call)
        assert caught.value.code == 'reconnect_required'
    double.expired = False
    repo.mutate('alice', lambda b: b['provider_connections']['instamart'].update(status='authentication_required'))
    for call in (provider.view('user-1'), provider.search('user-1', 'milk')):
        with pytest.raises(ProviderError) as caught:
            run(call)
        assert caught.value.code == 'reconnect_required'


def test_missing_address_is_unavailable():
    repo, conn, double, provider = setup()
    repo.mutate('alice', lambda b: b['provider_connections']['instamart'].pop('delivery'))
    for call in (provider.search('user-1', 'milk'), provider.set_items('user-1', [CartItem(
            provider='instamart', product_id='spin', variant_id='sku', title='m', unit_price_paise=1, quantity=1, merchant='Instamart')])):
        with pytest.raises(ProviderError) as caught:
            run(call)
        assert caught.value.code == 'unavailable'


def test_null_priced_line_schema_incompatible():
    repo, conn, double, provider = setup()
    run(provider.set_items('user-1', run(provider.search('user-1', 'milk'))[:1]))
    double.null_price = True
    with pytest.raises(ProviderError) as caught:
        run(provider.view('user-1'))
    assert caught.value.code == 'schema_incompatible'


def test_failed_tool_call_is_unavailable():
    repo, conn, double, provider = setup()
    item = run(provider.search('user-1', 'milk'))[0]
    original = double.handler

    def failing(request):
        if b'"update_cart"' in request.content:
            body = json.loads(request.content)
            return httpx.Response(200, json={'jsonrpc': '2.0', 'id': body['id'], 'result': {
                'structuredContent': {'success': False, 'error': {'message': 'nope'}}}})
        return original(request)
    provider.transport = httpx.MockTransport(failing)
    with pytest.raises(ProviderError) as caught:
        run(provider.set_items('user-1', [item]))
    assert caught.value.code == 'unavailable'


def test_pin_writes_only_cart_tools(tmp_path):
    double = Double()
    double.tools = list(REVIEWED) + list(instamart_cart.CONTRACT.values()) + [{'name': 'checkout', 'inputSchema': {}}]
    out = tmp_path / 'tools.json'
    run(instamart_cart.pin('token', httpx.MockTransport(double.handler), out))
    assert [t['name'] for t in json.loads(out.read_text())] == ['get_cart', 'update_cart', 'clear_cart']


def test_user_line_same_sku_not_adopted():
    repo, conn, double, provider = setup()
    item = run(provider.search('user-1', 'milk'))[0]
    double.cart = {'sku': 3}  # the user's own line, same sku as a wanted one
    result = run(provider.set_items('user-1', [item]))
    assert result.items == [] and result.missing == [item.title + ' (already in your cart)']
    assert double.cart == {'sku': 3} and 'update_cart' not in double.names()
    run(provider.set_items('user-1', []))
    assert double.cart == {'sku': 3}


def test_post_write_read_failure_keeps_managed():
    repo, conn, double, provider = setup()
    item = run(provider.search('user-1', 'milk'))[0]
    original, state = provider.transport.handler, {'wrote': False}

    def flaky(request):
        body = json.loads(request.content)
        name = body.get('params', {}).get('name')
        if name == 'get_cart' and state['wrote']:
            return httpx.Response(500)
        if name == 'update_cart':
            state['wrote'] = True
        return original(request)
    provider.transport = httpx.MockTransport(flaky)
    with pytest.raises(ProviderError):
        run(provider.set_items('user-1', [item]))
    assert double.cart == {'sku': 1}
    state['wrote'] = False
    run(provider.set_items('user-1', []))
    assert double.cart == {}


def test_parse_cart_rejects_unconvertible_quantity():
    for bad in (float('inf'), float('nan')):
        with pytest.raises(Exception) as caught:
            instamart_cart.parse_cart({'items': [dict(spinId='a', skuId='b', quantity=bad)]})
        assert caught.value.code == 'schema_incompatible'

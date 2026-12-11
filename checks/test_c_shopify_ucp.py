"""C3: Shopify UCP CartProvider, against an in-process fake store (httpx.MockTransport, no network)."""
import asyncio
import json
import os
from decimal import Decimal

import httpx
import pytest

from marketplace.commerce import shopify_ucp
from marketplace.commerce.shopify_ucp import ShopifyUcpProvider, UcpProfile, discover
from marketplace.core.contracts import CartItem, ProviderError

PROFILE_URL = 'https://scout.example/.well-known/ucp'
PUBLIC = lambda host: ['93.184.216.34']  # noqa: E731
VARIANTS = {'gid://shopify/ProductVariant/1': ('gid://shopify/Product/10', 'Ghee 500 ml', 89900),
            'gid://shopify/ProductVariant/2': ('gid://shopify/Product/11', 'Honey 250 g', 34900)}


def run(coro):
    return asyncio.run(coro)


class Store:
    def __init__(self, domain='shop.example', currency='INR', advertises=True):
        self.domain, self.currency, self.advertises = domain, currency, advertises
        self.calls, self.carts, self.down, self.expire_carts = [], {}, False, False

    def names(self):
        return [c for c in self.calls]

    def handler(self, request):
        assert request.url.scheme == 'https' and request.url.host == self.domain
        if self.down:
            return httpx.Response(503)
        if request.url.path == '/.well-known/ucp':
            if not self.advertises:
                return httpx.Response(404)
            return httpx.Response(200, json={'ucp': {
                'version': '2026-08-25',
                'services': {'dev.ucp.shopping': [{'version': '2026-08-25', 'transport': 'mcp',
                                                   'endpoint': f'https://{self.domain}/api/ucp/mcp'}]},
                'capabilities': {'dev.ucp.shopping.cart': [{'version': '2026-04-08'}],
                                 'dev.ucp.shopping.checkout': [{'version': '2026-04-08'}]}}})
        assert request.url.path == '/api/ucp/mcp'
        body = json.loads(request.content)
        name, args = body['params']['name'], body['params']['arguments']
        assert args['meta']['ucp-agent']['profile'] == PROFILE_URL
        self.calls.append(name)

        def reply(**structured):
            return httpx.Response(200, json={'jsonrpc': '2.0', 'id': body['id'],
                                             'result': {'structuredContent': structured}})
        if name == 'search_catalog':
            q = args['catalog']['query'].lower()
            return reply(products=[
                {'id': pid, 'title': t, 'variants': [{'id': vid, 'title': t, 'price': {'amount': a, 'currency': self.currency},
                                                      'availability': {'available': True}}]}
                for vid, (pid, t, a) in VARIANTS.items() if q in t.lower()])
        if name in ('create_cart', 'update_cart'):
            if name == 'update_cart':
                cid = args['id']
                if self.expire_carts or cid not in self.carts:
                    return reply(cart={'messages': [{'type': 'error', 'code': 'not_found', 'severity': 'unrecoverable'}]})
            else:
                cid = f'gid://shopify/Cart/c{len(self.carts) + 1}'
            self.carts[cid] = [(l['item']['id'], l['quantity']) for l in args['cart']['line_items']]
        if name == 'get_cart':
            cid = args['id']
        if name in ('create_cart', 'update_cart', 'get_cart'):
            return reply(cart={'id': cid, 'currency': self.currency, 'line_items': [
                {'id': f'li{i}', 'quantity': q, 'item': {'id': v, 'title': VARIANTS[v][1], 'price': VARIANTS[v][2]}}
                for i, (v, q) in enumerate(self.carts[cid])]})
        return httpx.Response(200, json={'jsonrpc': '2.0', 'id': body['id'], 'error': {'code': -32601, 'message': name}})


def provider(*stores, **kw):
    by_host = {s.domain: s for s in stores}
    transport = httpx.MockTransport(lambda r: by_host[r.url.host].handler(r))
    return ShopifyUcpProvider([s.domain for s in stores], transport=transport, agent_profile_url=PROFILE_URL,
                              resolver=PUBLIC, **kw)


def item(vid='gid://shopify/ProductVariant/1', qty=1, merchant='shop.example', price=89900):
    return CartItem(provider='shopify', product_id='p', variant_id=vid, title='x', unit_price_paise=price,
                    quantity=qty, merchant=merchant)


def test_discover_reads_well_known():
    store = Store()
    profile = run(discover('shop.example', transport=httpx.MockTransport(store.handler), resolver=PUBLIC))
    assert profile == UcpProfile(domain='shop.example', mcp_url='https://shop.example/api/ucp/mcp',
                                 capabilities=['dev.ucp.shopping.cart', 'dev.ucp.shopping.checkout'])


def test_discover_none_when_store_does_not_advertise_ucp():
    store = Store(advertises=False)
    assert run(discover('shop.example', transport=httpx.MockTransport(store.handler), resolver=PUBLIC)) is None
    with pytest.raises(ProviderError) as e:
        run(provider(store).search('u1', 'ghee'))
    assert e.value.code == 'unavailable'


@pytest.mark.parametrize('domain,ips', [('http://shop.example', ['93.184.216.34']), ('shop.example', ['127.0.0.1']),
                                        ('shop.example', ['10.0.0.5']), ('shop.example', ['169.254.169.254']),
                                        ('shop.example', ['::1']), ('shop.example', ['93.184.216.34', '192.168.1.1']),
                                        ('127.0.0.1', ['127.0.0.1']), ('localhost', ['127.0.0.1'])])
def test_discover_refuses_non_https_and_private_hosts(domain, ips):
    def boom(request):
        raise AssertionError('no request may be made')
    with pytest.raises(ProviderError) as e:
        run(discover(domain, transport=httpx.MockTransport(boom), resolver=lambda h: ips))
    assert e.value.code == 'unavailable'


def test_discover_refuses_private_mcp_endpoint_and_redirects_and_oversize():
    store = Store()

    def evil(request):
        return httpx.Response(200, json={'ucp': {'services': {'dev.ucp.shopping': [
            {'transport': 'mcp', 'endpoint': 'https://169.254.169.254/api/ucp/mcp'}]}, 'capabilities': {}}})
    resolver = lambda h: ['169.254.169.254'] if h.startswith('169') else ['93.184.216.34']  # noqa: E731
    with pytest.raises(ProviderError):
        run(discover('shop.example', transport=httpx.MockTransport(evil), resolver=resolver))
    redirect = lambda r: httpx.Response(302, headers={'location': 'https://127.0.0.1/'})  # noqa: E731
    assert run(discover('shop.example', transport=httpx.MockTransport(redirect), resolver=PUBLIC)) is None
    huge = lambda r: httpx.Response(200, content=b'{"ucp":"' + b'a' * (shopify_ucp.MAX_RESPONSE_BYTES + 1) + b'"}')  # noqa: E731
    with pytest.raises(ProviderError):
        run(discover('shop.example', transport=httpx.MockTransport(huge), resolver=PUBLIC))


def test_search_maps_to_cart_items_in_paise():
    inr = Store()
    items = run(provider(inr).search('u1', 'ghee'))
    assert [(i.provider, i.product_id, i.variant_id, i.unit_price_paise, i.merchant, i.quantity) for i in items] == [
        ('shopify', 'gid://shopify/Product/10', 'gid://shopify/ProductVariant/1', 89900, 'shop.example', 1)]


def test_search_converts_usd_cents_with_inr_per_usd():
    usd = Store('us.example', currency='USD')
    items = run(provider(usd, inr_per_usd=Decimal('85')).search('u1', 'honey'))
    assert items[0].unit_price_paise == 34900 * 85  # cents * INR per USD, in paise


def test_search_skips_unknown_currency_and_survives_one_store_down():
    eur, good, down = Store('eu.example', currency='EUR'), Store(), Store('down.example')
    down.down = True
    items = run(provider(eur, good, down).search('u1', 'ghee'))
    assert [i.merchant for i in items] == ['shop.example']


def test_cart_created_once_per_user_per_store():
    store = Store()
    p = provider(store)
    first = run(p.set_items('u1', [item(qty=2)]))
    run(p.set_items('u1', [item(qty=3)]))
    run(p.set_items('u2', [item(qty=1)]))
    assert store.calls == ['create_cart', 'update_cart', 'create_cart']
    assert len(store.carts) == 2
    assert first.items[0].quantity == 2 and first.subtotal_paise == 2 * 89900 and first.provider == 'shopify'
    assert first.items[0].merchant == 'shop.example'
    assert run(p.view('u1')).items[0].quantity == 3


def test_cart_ids_live_in_injected_mapping():
    store, carts = Store(), {}
    run(provider(store, carts=carts).set_items('u1', [item()]))
    assert list(carts) == [('u1', 'shop.example')]
    # a fresh provider with the same mapping updates instead of creating (Lane I persists this mapping)
    run(provider(store, carts=carts).set_items('u1', [item(qty=2)]))
    assert store.calls == ['create_cart', 'update_cart']


def test_expired_cart_is_recreated():
    store = Store()
    p = provider(store)
    run(p.set_items('u1', [item()]))
    store.expire_carts = True
    store.carts.clear()
    cart = run(p.set_items('u1', [item(qty=2)]))
    assert store.calls == ['create_cart', 'update_cart', 'create_cart'] and cart.items[0].quantity == 2


def test_view_merges_stores_and_hash_is_stable():
    a, b = Store('a.example'), Store('b.example')
    p = provider(a, b)
    cart = run(p.set_items('u1', [item(merchant='a.example'),
                                  item('gid://shopify/ProductVariant/2', 2, merchant='b.example')]))
    assert [i.merchant for i in cart.items] == ['a.example', 'b.example']
    assert cart.subtotal_paise == 89900 + 2 * 34900
    assert run(p.view('u1')).content_hash == cart.content_hash
    run(p.set_items('u1', [item(merchant='a.example', qty=2)]))
    assert run(p.view('u1')).content_hash != cart.content_hash


def test_quantity_limits_and_unknown_store_go_to_missing():
    store = Store()
    cart = run(provider(store).set_items('u1', [item(qty=21), item(qty=0), item(merchant='other.example'),
                                                item('gid://shopify/ProductVariant/2', 2)]))
    assert [i.variant_id for i in cart.items] == ['gid://shopify/ProductVariant/2']
    assert len(cart.missing) == 3


def test_checkout_tools_never_called():
    store = Store()
    p = provider(store)
    run(p.search('u1', 'ghee'))
    run(p.set_items('u1', [item()]))
    run(p.view('u1'))
    assert set(store.calls) <= {'search_catalog', 'create_cart', 'update_cart', 'get_cart'}
    assert not set(store.calls) & shopify_ucp.CHECKOUT_TOOLS
    assert {'create_checkout', 'complete_checkout', 'update_checkout'} <= shopify_ucp.CHECKOUT_TOOLS
    with pytest.raises(ProviderError):  # the allow-list refuses anything else outright
        run(p._tool(run(p._profile('shop.example')), 'complete_checkout', {}))
    assert 'complete_checkout' not in store.calls


def test_store_down_marks_only_shopify_unavailable():
    store = Store()
    p = provider(store)
    run(p.set_items('u1', [item()]))
    store.down = True
    for coro in (p.search('u1', 'ghee'), p.set_items('u1', [item()]), p.view('u1')):
        with pytest.raises(ProviderError) as e:
            run(coro)
        assert e.value.code == 'unavailable'


def test_malformed_cart_is_schema_incompatible():
    store = Store()
    p = provider(store)
    store.handler_orig = store.handler

    def bad(request):
        if request.url.path == '/api/ucp/mcp':
            return httpx.Response(200, json={'jsonrpc': '2.0', 'id': 1, 'result': {'structuredContent': {'cart': {'currency': 'INR', 'line_items': [{'quantity': 'x'}]}}}})
        return store.handler_orig(request)
    p = ShopifyUcpProvider(['shop.example'], transport=httpx.MockTransport(bad), agent_profile_url=PROFILE_URL, resolver=PUBLIC)
    with pytest.raises(ProviderError) as e:
        run(p.set_items('u1', [item()]))
    assert e.value.code == 'schema_incompatible'


@pytest.mark.skipif(os.environ.get('SCOUT_LIVE_UCP') != '1' or not os.environ.get('SCOUT_UCP_STORE'),
                    reason='set SCOUT_LIVE_UCP=1 and SCOUT_UCP_STORE=<domain> to run against a real store')
def test_live_discover_search_create_cart_only():
    domain = os.environ['SCOUT_UCP_STORE']
    profile = run(discover(domain))
    assert profile and 'dev.ucp.shopping.cart' in profile.capabilities
    p = ShopifyUcpProvider([domain], agent_profile_url=os.environ.get('SCOUT_UCP_AGENT_PROFILE', PROFILE_URL))
    found = run(p.search('live-test', os.environ.get('SCOUT_UCP_QUERY', 'a'), limit=1))
    assert found
    assert run(p.set_items('live-test', found[:1])).items  # create_cart only; never any checkout tool


# --- fix round 1 -------------------------------------------------------------------------------
def _search_store(domain, products):
    def handler(request):
        if request.url.path == '/.well-known/ucp':
            return Store(domain).handler(request)
        body = json.loads(request.content)
        return httpx.Response(200, json={'jsonrpc': '2.0', 'id': 1, 'result': {'structuredContent': {'products': products}}})
    return handler


@pytest.mark.parametrize('products', [5, [{'id': 'p', 'variants': [{'id': 7, 'title': 't', 'price': {'amount': 1, 'currency': 'INR'}}]}],
                                      [{'id': 'p', 'variants': 3}], ['x'], [{'id': ['p'], 'variants': [{'id': 'v', 'price': {'amount': 1, 'currency': 'INR'}}]}]])
def test_search_survives_one_store_with_malformed_data(products):
    good = Store()
    handlers = {'shop.example': good.handler, 'odd.example': _search_store('odd.example', products)}
    p = ShopifyUcpProvider(list(handlers), transport=httpx.MockTransport(lambda r: handlers[r.url.host](r)),
                           agent_profile_url=PROFILE_URL, resolver=PUBLIC)
    assert [i.merchant for i in run(p.search('u1', 'ghee'))] == ['shop.example']


def test_search_non_integer_price_is_skipped_and_cart_price_is_schema_incompatible():
    for price in (12.5, '89900', True, None):
        handlers = {'shop.example': _search_store('shop.example', [{'id': 'p', 'variants': [
            {'id': 'v', 'title': 't', 'price': {'amount': price, 'currency': 'INR'}}]}])}
        p = ShopifyUcpProvider(['shop.example'], transport=httpx.MockTransport(lambda r: handlers['shop.example'](r)),
                               agent_profile_url=PROFILE_URL, resolver=PUBLIC)
        assert run(p.search('u1', 'x')) == []
    store = Store()
    store.handler_orig = store.handler

    def bad_price(request):
        if request.url.path == '/api/ucp/mcp':
            return httpx.Response(200, json={'jsonrpc': '2.0', 'id': 1, 'result': {'structuredContent': {'cart': {
                'id': 'c', 'currency': 'INR', 'line_items': [{'quantity': 1, 'item': {'id': 'v', 'price': 12.5}}]}}}})
        return store.handler_orig(request)
    p = ShopifyUcpProvider(['shop.example'], transport=httpx.MockTransport(bad_price), agent_profile_url=PROFILE_URL, resolver=PUBLIC)
    with pytest.raises(ProviderError) as e:
        run(p.set_items('u1', [item()]))
    assert e.value.code == 'schema_incompatible'


def test_host_is_rechecked_before_every_tool_call():
    store, ips = Store(), ['93.184.216.34']
    p = ShopifyUcpProvider(['shop.example'], transport=httpx.MockTransport(store.handler),
                           agent_profile_url=PROFILE_URL, resolver=lambda h: ips)
    assert run(p.search('u1', 'ghee'))
    ips[:] = ['127.0.0.1']  # DNS flips after discovery
    calls = len(store.calls)
    with pytest.raises(ProviderError) as e:
        run(p.search('u1', 'ghee'))
    assert e.value.code == 'unavailable'
    with pytest.raises(ProviderError) as e:
        run(p.set_items('u1', [item()]))
    assert e.value.code == 'unavailable' and len(store.calls) == calls


def test_ipv4_mapped_ipv6_private_addresses_are_refused():
    def boom(request):
        raise AssertionError('no request may be made')
    for ip in ('::ffff:127.0.0.1', '::ffff:10.0.0.1', '::ffff:169.254.169.254'):
        with pytest.raises(ProviderError) as e:
            run(discover('shop.example', transport=httpx.MockTransport(boom), resolver=lambda h, ip=ip: [ip]))
        assert e.value.code == 'unavailable'


@pytest.mark.parametrize('rate', ['0', '-1', 'abc', 'nan', 'inf', ''])
def test_invalid_inr_per_usd_is_rejected(rate, monkeypatch):
    with pytest.raises(ValueError):
        ShopifyUcpProvider(['shop.example'], agent_profile_url=PROFILE_URL, inr_per_usd=rate)
    monkeypatch.setenv('SCOUT_INR_PER_USD', rate)
    with pytest.raises(ValueError):
        ShopifyUcpProvider(['shop.example'], agent_profile_url=PROFILE_URL)


def test_invalid_url_is_unavailable():
    async def go():
        async with shopify_ucp._client(None) as client:
            await shopify_ucp._http(client, 'GET', 'https://bad host/')
    with pytest.raises(ProviderError) as e:
        run(go())
    assert e.value.code == 'unavailable'

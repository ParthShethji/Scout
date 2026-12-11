"""C1: Zepto CartProvider adapter, against the in-process Zepto double (no network)."""
import asyncio

import pytest

pytest.importorskip('cryptography')

from checks.test_w5_zepto_cart import cart_setup
from marketplace.commerce.zepto_adapter import ZeptoCartProvider
from marketplace.core.contracts import CartItem, ProviderError
from marketplace.zepto_cart import ORDER_TOOLS, cart_hash


def setup():
    conn, double, cart = cart_setup()
    conn.repository.mutate('alice', lambda b: b['provider_connections']['zepto'].update(
        delivery=dict(address_id='home', label='Home', city='Bengaluru', version='v1')))
    provider = ZeptoCartProvider(conn, transport=double.transport(), connection_for=lambda user: 'alice')
    return conn, double, cart, provider


def run(coro):
    return asyncio.run(coro)


def test_search_returns_cart_items_in_paise():
    conn, double, cart, provider = setup()
    items = run(provider.search('user-1', 'candles'))
    assert items == [CartItem(provider='zepto', product_id='sp-candles', variant_id='pv-candles', title='Candles',
                              unit_price_paise=4500, quantity=1, merchant='Zepto')]
    assert len(run(provider.search('user-1', 'balloons', limit=1))) == 1


def test_set_items_then_view_matches_hash():
    conn, double, cart, provider = setup()
    candles = run(provider.search('user-1', 'candles'))[0]
    banner = run(provider.search('user-1', 'banner'))[0]
    bad = CartItem(provider='zepto', product_id='sp-x', variant_id='pv-x', title='Too many', unit_price_paise=1,
                   quantity=99, merchant='Zepto')
    result = run(provider.set_items('user-1', [candles.model_copy(update={'quantity': 2}), banner, bad]))
    assert result.subtotal_paise == 2 * 4500 + 19900 and result.missing == ['Too many']
    viewed = run(provider.view('user-1'))
    assert viewed == result.model_copy(update={'missing': []})
    assert viewed.content_hash == cart_hash(run(cart.view('alice')))
    # set_items is a set: unlisted lines are removed, and re-running is a no-op.
    again = run(provider.set_items('user-1', [banner]))
    assert [i.variant_id for i in again.items] == ['pv-banner']
    calls = double.names().count('update_cart')
    run(provider.set_items('user-1', [banner]))
    assert double.names().count('update_cart') == calls


def test_expired_token_marks_only_that_provider():
    conn, double, cart, provider = setup()
    double.expired = True
    for call in (provider.search('user-1', 'candles'), provider.view('user-1'),
                 provider.set_items('user-1', [])):
        with pytest.raises(ProviderError) as caught:
            run(call)
        assert caught.value.code == 'reconnect_required'
    double.expired = False
    conn.repository.mutate('alice', lambda b: b['provider_connections']['zepto'].update(status='authentication_required'))
    with pytest.raises(ProviderError) as caught:
        run(provider.view('user-1'))
    assert caught.value.code == 'reconnect_required'


def test_order_tools_never_called():
    conn, double, cart, provider = setup()
    item = run(provider.search('user-1', 'candles'))[0]
    run(provider.set_items('user-1', [item]))
    run(provider.view('user-1'))
    assert double.names() and not ORDER_TOOLS & set(double.names())
    assert not {'create_order', 'create_upi_reserve_pay_order', 'get_payment_methods'} & set(double.names())


def test_user_own_lines_untouched():
    conn, double, cart, provider = setup()
    run(cart.add('alice', 'pv-balloons-xl', 'sp-balloons-xl', 2))  # the user's own line
    candles = run(provider.search('user-1', 'candles'))[0]
    result = run(provider.set_items('user-1', [candles]))
    assert double.cart[('pv-balloons-xl', 'sp-balloons-xl')] == 2
    assert [i.variant_id for i in result.items] == ['pv-candles'] and result.subtotal_paise == 4500
    viewed = run(provider.view('user-1'))
    assert [i.variant_id for i in viewed.items] == ['pv-candles'] and viewed.content_hash == result.content_hash


def test_set_items_empty_clears_only_managed_lines():
    conn, double, cart, provider = setup()
    run(cart.add('alice', 'pv-balloons-xl', 'sp-balloons-xl', 2))
    run(provider.set_items('user-1', run(provider.search('user-1', 'candles'))))
    result = run(provider.set_items('user-1', []))
    assert result.items == [] and result.subtotal_paise == 0
    assert double.cart == {('pv-balloons-xl', 'sp-balloons-xl'): 2}


def test_missing_address_is_unavailable():
    conn, double, cart = cart_setup()
    provider = ZeptoCartProvider(conn, transport=double.transport(), connection_for=lambda user: 'alice')
    with pytest.raises(ProviderError) as caught:
        run(provider.search('user-1', 'candles'))
    assert caught.value.code == 'unavailable'


def test_null_priced_line_schema_incompatible():
    conn, double, cart, provider = setup()
    run(provider.set_items('user-1', run(provider.search('user-1', 'candles'))))
    original = double.cart_content
    double.cart_content = lambda: {'items': [dict(r, price=None) for r in original()['items']]}
    with pytest.raises(ProviderError) as caught:
        run(provider.view('user-1'))
    assert caught.value.code == 'schema_incompatible'


def test_over_limit_quantity_goes_to_missing():
    conn, double, cart, provider = setup()
    candles = run(provider.search('user-1', 'candles'))[0]
    result = run(provider.set_items('user-1', [candles.model_copy(update={'quantity': 21})]))
    assert result.missing == ['Candles'] and result.items == [] and double.cart == {}


def test_user_line_same_sku_not_adopted():
    conn, double, cart, provider = setup()
    run(cart.add('alice', 'pv-candles', 'sp-candles', 3))  # the user's own line, same sku as a wanted one
    candles = run(provider.search('user-1', 'candles'))[0].model_copy(update={'quantity': 1})
    result = run(provider.set_items('user-1', [candles]))
    assert result.items == [] and result.missing == ['Candles (already in your cart)']
    assert double.cart == {('pv-candles', 'sp-candles'): 3}
    run(provider.set_items('user-1', []))
    assert double.cart == {('pv-candles', 'sp-candles'): 3}


def test_post_write_read_failure_keeps_managed():
    from commerce.discovery.providers import ProviderError as DiscoveryError
    conn, double, cart, provider = setup()
    candles = run(provider.search('user-1', 'candles'))[0]
    real = provider.cart.update

    async def failing(cid, changes):
        await real(cid, changes)
        raise DiscoveryError('transport_unavailable')
    provider.cart.update = failing
    with pytest.raises(ProviderError):
        run(provider.set_items('user-1', [candles]))
    assert double.cart == {('pv-candles', 'sp-candles'): 1}
    provider.cart.update = real
    run(provider.set_items('user-1', []))
    assert double.cart == {}

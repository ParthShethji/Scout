"""W5 Zepto cart contract tests: HTTP doubles only, no Zepto account."""
import asyncio
import json
from pathlib import Path

import pytest

pytest.importorskip('cryptography')

from checks.test_zepto_contract import connected, login
from checks.test_w5_zepto_double import ZeptoDouble
from commerce.discovery.providers import ProviderError
from marketplace.zepto_cart import CART_TOOLS, CONTRACT, ORDER_TOOLS, ZeptoCart, cart_hash, enabled_tools
from marketplace.zepto_connection import CART_SCOPES, SCOPES, ZeptoConnections
from marketplace.zepto_live import REVIEWED


def cart_setup():
    repo, conn, _ = connected()
    asyncio.run(login(conn))
    double = ZeptoDouble()
    return conn, double, ZeptoCart(conn, transport=double.transport())


def test_contract_holds_all_seven_tools_separately_from_search_contract():
    assert set(CONTRACT) == {'view_cart', 'update_cart', 'get_payment_methods', 'create_order',
                             'create_upi_reserve_pay_order', 'check_payment_status', 'get_order_detail'}
    assert CART_TOOLS.isdisjoint(ORDER_TOOLS)
    # Search contract is unchanged, so cart drift can never disable catalog search.
    assert {t['name'] for t in REVIEWED} == {'search_products', 'list_saved_addresses', 'select_saved_address'}
    assert CONTRACT['update_cart']['inputSchema']['required'] == ['deviceId', 'cartItems']


def test_add_view_remove_empty():
    conn, double, cart = cart_setup()
    added = asyncio.run(cart.add('alice', 'pv-balloons', 'sp-balloons', 2))
    assert added['items'] == [dict(product_variant_id='pv-balloons', store_product_id='sp-balloons',
                                   quantity=2, unit_price_paise=9900, name='Party Balloons')]
    assert added['subtotal_paise'] == 19800
    viewed = asyncio.run(cart.view('alice'))
    assert viewed == added
    changed = asyncio.run(cart.update('alice', [dict(product_variant_id='pv-balloons', store_product_id='sp-balloons', quantity=3),
                                               dict(product_variant_id='pv-candles', store_product_id='sp-candles', quantity=1)]))
    assert changed['subtotal_paise'] == 3 * 9900 + 4500
    assert cart_hash(changed) != cart_hash(added)
    asyncio.run(cart.remove('alice', 'pv-balloons', 'sp-balloons'))
    asyncio.run(cart.remove('alice', 'pv-candles', 'sp-candles'))
    assert asyncio.run(cart.view('alice')) == {'items': [], 'subtotal_paise': 0}
    update = next(c for c in double.calls if c['name'] == 'update_cart')['arguments']
    assert update['replaceCart'] is False and update['deviceId'].startswith('scout-')
    assert set(double.names()) == CART_TOOLS


@pytest.mark.parametrize('drifted', ['update_cart', 'view_cart'])
def test_schema_drift_fails_closed_without_calling_tool(drifted):
    conn, double, cart = cart_setup()
    double.drift = {drifted}
    with pytest.raises(ProviderError, match='schema_incompatible'):
        asyncio.run(cart.add('alice', 'pv-balloons', 'sp-balloons'))
    if drifted == 'view_cart':
        with pytest.raises(ProviderError, match='schema_incompatible'):
            asyncio.run(cart.view('alice'))
    else:  # Only the drifted tool is disabled; reading the cart still works.
        assert asyncio.run(cart.view('alice'))['items'] == []
    assert drifted not in double.names()
    assert drifted not in enabled_tools(double.tools())


def test_missing_tool_is_disabled_and_unexpected_output_fails_closed():
    conn, double, cart = cart_setup()
    tools = [t for t in double.tools() if t['name'] != 'view_cart']
    assert 'view_cart' not in enabled_tools(tools) and 'update_cart' in enabled_tools(tools)
    double.cart_content = lambda: {'cartItems': []}  # Shape other than the live one.
    with pytest.raises(ProviderError, match='schema_incompatible'):
        asyncio.run(cart.view('alice'))


@pytest.mark.parametrize('where', ['server', 'credentials'])
def test_session_expired_is_explicit(where):
    conn, double, cart = cart_setup()
    if where == 'server':
        double.expired = True
    else:
        conn.repository.mutate('alice', lambda b: b['provider_connections']['zepto'].update(status='authentication_required'))
    with pytest.raises(ProviderError, match='zepto_session_expired'):
        asyncio.run(cart.add('alice', 'pv-balloons', 'sp-balloons'))
    with pytest.raises(ProviderError, match='zepto_session_expired'):
        asyncio.run(cart.view('alice'))
    assert double.calls == []


def test_cart_module_refuses_order_tools_and_bad_quantities():
    conn, double, cart = cart_setup()
    for name in ORDER_TOOLS:
        with pytest.raises(ProviderError, match='unsupported_capability'):
            asyncio.run(cart._call(None, frozenset(CONTRACT), name, {}))
    for quantity in (-1, 21, 1.5, True):
        with pytest.raises(ProviderError, match='invalid_quantity'):
            asyncio.run(cart.update('alice', [dict(product_variant_id='a', store_product_id='b', quantity=quantity)]))
    assert double.calls == []


def test_cart_scopes_are_opt_in_and_pinned():
    from cryptography.fernet import Fernet
    repo, conn, _ = connected()
    assert conn.scopes == SCOPES and 'tools:write' not in SCOPES
    widened = ZeptoConnections(repo, Fernet.generate_key(), 'http://localhost/cb', scopes=CART_SCOPES)
    assert 'dev.ucp.shopping.cart:manage' in widened.scopes and 'order:manage' not in widened.scopes
    with pytest.raises(ValueError):
        ZeptoConnections(repo, Fernet.generate_key(), 'http://localhost/cb', scopes=SCOPES + ' dev.ucp.shopping.order:manage')


def test_reviewed_contract_file_is_plain_schema_only():
    raw = json.loads(Path('marketplace/zepto_cart_tools.json').read_text())
    assert all(set(t) <= {'name', 'inputSchema', 'outputSchema'} for t in raw)

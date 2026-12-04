"""D3 W5: fill a Zepto cart from party-planner lines, then a test-mode receipt. HTTP doubles only."""
import asyncio

import pytest

pytest.importorskip('cryptography')

from checks.test_d3_zepto_order import NOW, FakeApprovalGate
from checks.test_w5_zepto_cart import cart_setup
from commerce.discovery.providers import ProviderError
from marketplace.zepto_cart import ORDER_TOOLS, cart_hash
from marketplace.zepto_order_gate import execute
from marketplace.zepto_party import ZeptoPartyCart

DEMO_LINES = [
    dict(line_id='cake', kind='custom_cake', source_tier='p2p', quantity=1, items=['chocolate eggless cake'],
         budget_share_paise=300000),
    dict(line_id='decor', kind='decorations', source_tier='quick_commerce', quantity=1,
         items=['balloons', 'birthday banner', 'candles', 'party poppers'], budget_share_paise=100000),
]


def party_setup(delivery=True):
    conn, double, cart = cart_setup()
    if delivery:
        conn.repository.mutate('alice', lambda b: b['provider_connections']['zepto'].update(
            delivery=dict(address_id='home', label='Home', city='Bengaluru', version='v1')))
    return conn, double, cart, ZeptoPartyCart(conn, cart=cart, transport=double.transport())


def fill(party, lines=DEMO_LINES):
    return asyncio.run(party.fill('alice', lines))


def test_fill_cart_from_demo_decoration_lines():
    conn, double, cart, party = party_setup()
    summary = fill(party)
    decor = summary['lines'][0]
    assert summary['skipped_lines'] == [dict(line_id='cake', reason='not_quick_commerce')]
    # Fair share of ₹1,000 over four phrases skips the ₹399 balloons and ₹899 LED banner.
    assert [p['title'] for p in decor['picks']] == ['Party Balloons', 'Happy Birthday Banner', 'Candles',
                                                    'Party Poppers 5 pack']
    assert decor['misses'] == [] and decor['within_budget'] and decor['planned_paise'] == 59200
    assert summary['subtotal_paise'] == 9900 + 19900 + 4500 + 24900 == 59200
    assert [(i['product_variant_id'], i['quantity']) for i in summary['items']] == [
        ('pv-balloons', 1), ('pv-banner', 1), ('pv-candles', 1), ('pv-poppers', 1)]
    assert summary['cart_hash'] == cart_hash(asyncio.run(cart.view('alice')))
    assert summary['fees_paise'] is None and summary['fees_note'] and summary['unplanned_items'] == []
    searches = [c['arguments'] for c in double.calls if c['name'] == 'search_products']
    assert searches == [{'query': q, 'pageNumber': 0} for q in DEMO_LINES[1]['items']]  # No budget leaves.
    assert double.names().count('update_cart') == 1
    update = next(c for c in double.calls if c['name'] == 'update_cart')['arguments']
    assert update['replaceCart'] is False and len(update['cartItems']) == 4
    assert not ORDER_TOOLS & set(double.names())


def test_over_budget_out_of_stock_and_invalid_lines_are_reported_not_carted():
    conn, double, cart, party = party_setup()
    double.stock['pv-poppers'] = 0
    lines = [dict(line_id='tight', kind='decorations', source_tier='quick_commerce', quantity=2,
                  items=['birthday banner', 'party poppers', 'unknown thing'], budget_share_paise=30000),
             dict(line_id='bad', source_tier='quick_commerce', quantity=0, items=['candles'], budget_share_paise=100),
             dict(line_id='nobudget', source_tier='quick_commerce', quantity=1, items=['candles'])]
    summary = fill(party, lines)
    tight = summary['lines'][0]
    assert tight['picks'] == [] and tight['planned_paise'] == 0
    assert tight['misses'] == [dict(phrase='birthday banner', reason='over_budget', product_variant_id='pv-banner',
                                    store_product_id='sp-banner', title='Happy Birthday Banner', quantity=2,
                                    unit_price_paise=19900),
                               dict(phrase='party poppers', reason='no_match'),
                               dict(phrase='unknown thing', reason='no_match')]
    assert summary['skipped_lines'] == [dict(line_id='bad', reason='invalid_quantity'),
                                        dict(line_id='nobudget', reason='invalid_budget')]
    assert summary['items'] == [] and 'update_cart' not in double.names()


def test_existing_cart_items_are_shown_and_live_prices_win():
    conn, double, cart, party = party_setup()
    asyncio.run(cart.add('alice', 'pv-balloons-xl', 'sp-balloons-xl'))  # Already in the user's cart.
    lines = [dict(line_id='c', kind='decorations', source_tier='quick_commerce', quantity=3, items=['candles'],
                  budget_share_paise=13500)]
    original = double.cart_content
    double.cart_content = lambda: {'cartItems': [dict(r, price=r['price'] + 100 if r['productVariantId'] == 'pv-candles'
                                                      else r['price']) for r in original()['cartItems']]}
    summary = fill(party, lines)
    line = summary['lines'][0]
    assert line['picks'][0]['search_price_paise'] == 4500 and line['picks'][0]['unit_price_paise'] == 4600
    assert line['planned_paise'] == 13800 and line['within_budget'] is False
    assert [i['product_variant_id'] for i in summary['unplanned_items']] == ['pv-balloons-xl']
    assert summary['subtotal_paise'] == 39900 + 13800


@pytest.mark.parametrize('where', ['server', 'credentials'])
def test_session_expired_during_fill_is_explicit(where):
    conn, double, cart, party = party_setup()
    if where == 'server':
        double.expired = True
    else:
        conn.repository.mutate('alice', lambda b: b['provider_connections']['zepto'].update(status='authentication_required'))
    with pytest.raises(ProviderError, match='zepto_session_expired'):
        fill(party)
    assert 'update_cart' not in double.names()


def test_fill_requires_saved_delivery_address():
    conn, double, cart, party = party_setup(delivery=False)
    with pytest.raises(ProviderError, match='delivery_address_required'):
        fill(party)
    assert double.calls == []


def test_party_flow_fill_approve_dry_run_receipt():
    conn, double, cart, party = party_setup()
    summary = fill(party)
    gate = FakeApprovalGate()
    approval = gate.approve('party-1', dict(items=summary['items'], subtotal_paise=summary['subtotal_paise']))
    assert approval.content_hash == summary['cart_hash']
    receipt = asyncio.run(execute('party-1', cart, gate, owner='alice', now=NOW))
    assert receipt['order_placed'] is False and receipt['cart_hash'] == summary['cart_hash']
    assert receipt['subtotal_paise'] == 59200 and gate.consumed == {approval.approval_id}
    assert not ORDER_TOOLS & set(double.names())


def test_planner_line_keeps_its_fair_share_with_per_item_quantities():
    """Day 4 fix: one planner line stays one line, so cheap picks leave room for the next phrase."""
    from types import SimpleNamespace as NS
    from marketplace.party_checkout import zepto_lines
    item = lambda phrase, quantity: NS(phrase=phrase, quantity=quantity)  # noqa: E731
    plan = NS(lines=[
        NS(line_id='p-cake', kind='cake', source_tier='p2p', quantity=1, items=[item('1.5 kg cake', 1)],
           budget_share_paise=240000),
        NS(line_id='p-decorations', kind='decorations', source_tier='quick_commerce', quantity=7,
           items=[item('balloons', 2), item('banner', 1), item('candles', 1), item('party poppers', 3)],
           budget_share_paise=144000)])
    lines = zepto_lines(plan)
    assert lines == [dict(line_id='p-decorations', kind='decorations', source_tier='quick_commerce', quantity=7,
                          items=[dict(phrase='balloons', quantity=2), dict(phrase='banner', quantity=1),
                                 dict(phrase='candles', quantity=1), dict(phrase='party poppers', quantity=3)],
                          budget_share_paise=144000)]
    conn, double, cart, party = party_setup()
    decor = fill(party, lines)['lines'][0]
    # An even per-item split (₹360 each) would have dropped the ₹747 poppers; the line share does not.
    assert [(p['phrase'], p['quantity']) for p in decor['picks']] == [('balloons', 2), ('banner', 1), ('candles', 1),
                                                                     ('party poppers', 3)]
    assert decor['misses'] == [] and decor['planned_paise'] == 2 * 9900 + 19900 + 4500 + 3 * 24900
    assert decor['within_budget'] and decor['line_id'] == 'p-decorations'
    searches = [c['arguments']['query'] for c in double.calls if c['name'] == 'search_products']
    assert searches == ['balloons', 'banner', 'candles', 'party poppers']


def test_item_quantities_are_validated():
    conn, double, cart, party = party_setup()
    summary = fill(party, [dict(line_id='q', source_tier='quick_commerce', items=[dict(phrase='candles', quantity=0)],
                                budget_share_paise=1000),
                           dict(line_id='r', source_tier='quick_commerce', items=[dict(phrase=' ', quantity=1)],
                                budget_share_paise=1000)])
    assert summary['skipped_lines'] == [dict(line_id='q', reason='invalid_quantity'),
                                        dict(line_id='r', reason='invalid_items')]
    assert double.calls == [] or 'search_products' not in double.names()

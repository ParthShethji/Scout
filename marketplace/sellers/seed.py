"""Additive, idempotent seed for the simulated Bangalore bakeries (category food.bakery.cakes).

Kept separate from ``marketplace.seed.seed`` so the 60-seller/300-listing fixture is unchanged.
Listing ``price`` is the public "from" price (1 kg, plain, delivered); ``min_acceptable_price``
is a listing-wide lower bound for the smallest cake. The per-cake negotiation floor is
derived privately by the seller's ``ConcessionPolicy`` and is never stored.
"""
from __future__ import annotations

from marketplace.db import dumps
from marketplace.providers import MockEmbeddingProvider
from marketplace.sellers.registry import SELLERS

CAKE_CATEGORY = 'food.bakery.cakes'
CITY = 'Bengaluru'
CAKE_LISTINGS = [
    # listing_id, seller_id, flavour, title
    ('crumbs-chocolate', 'crumbs', 'chocolate', 'Crumbs & Co. chocolate truffle cake, made to order'),
    ('crumbs-red-velvet', 'crumbs', 'red velvet', 'Crumbs & Co. red velvet cake, made to order'),
    ('crumbs-black-forest', 'crumbs', 'black forest', 'Crumbs & Co. black forest cake, made to order'),
    ('sugar-rush-chocolate', 'sugar-rush', 'chocolate', 'Sugar Rush Bakery chocolate cake, made to order'),
]
AGENTS = [
    # agent_id, owner_id, name, status, completed, disputed, rating, response secs
    ('crumbs', 'owner-crumbs', 'Crumbs & Co.', 'active', 42, 1, 4.7, 30.0),
    ('sugar-rush', 'owner-sugar-rush', 'Sugar Rush Bakery', 'active', 18, 0, 4.6, 25.0),
]


def cake_listings() -> list[dict]:
    embedding, rows = MockEmbeddingProvider(), []
    for listing_id, seller_id, flavour, title in CAKE_LISTINGS:
        record = SELLERS[seller_id]
        menu = record.shop.menu
        spec = menu.flavours[flavour]
        attrs = {'flavour': flavour, 'eggless': 'true' if spec.eggless_available else 'false',
                 'custom_message': 'true', 'sizes': '0.5-5 kg', 'shop': record.name}
        price = spec.per_kg_paise + menu.delivery_paise
        smallest = spec.per_kg_paise // 2 + menu.delivery_paise
        rows.append(dict(listing_id=listing_id, agent_id=seller_id, title=title,
                         description=f'{title}. Simulated seller agent for the Scout demo; quotes per flavour, size, eggless, message and delivery slot.',
                         category=CAKE_CATEGORY, attributes=attrs, price=price,
                         min_acceptable_price=-(-smallest * record.policy.floor_bps // 10000),
                         stock=20, city=CITY, ships_to=[CITY], accepted_rails=['crypto'],
                         embedding=embedding.embed(CAKE_CATEGORY + ' cake ' + ' '.join(attrs.values()))))
    return rows


def seed_cake_shops(db) -> dict:
    with db.tx() as c:
        if c.one("SELECT agent_id FROM agents WHERE agent_id='crumbs'"):
            return {'created': False}
        c.execute('INSERT INTO categories VALUES (?) ON CONFLICT DO NOTHING', (CAKE_CATEGORY,))
        c.executemany('INSERT INTO agents VALUES (?,?,?,?,?,?,?,?)', AGENTS)
        rows = cake_listings()
        c.executemany('INSERT INTO listings VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)',
                      [[dumps(v) if isinstance(v, (dict, list)) else v for v in row.values()] for row in rows])
    return {'created': True, 'sellers': len(AGENTS), 'listings': len(rows), 'category': CAKE_CATEGORY}

"""Opt-in additive synthetic inventory loader; never resets an existing schema.

Run explicitly with ``python -m marketplace.expanded_seed`` after normal setup.
This module is not invoked during application startup or discovery.
"""
from commerce.catalog_expansion import offers
from marketplace.category_registry import CATEGORIES
from marketplace.providers import MockEmbeddingProvider
from marketplace.db import Database, dumps


def generate():
    agents, listings = {}, []
    embedding = MockEmbeddingProvider()
    for offer in offers():
        aid = offer['seller_id']
        agents.setdefault(aid, dict(agent_id=aid, owner_id='owner_' + aid, name='Synthetic ' + aid,
            status='active', completed_deals=0, disputed_deals=0, avg_rating=0., avg_response_secs=30))
        attrs = {k: offer[k] for k in ('brand', 'model', 'condition', 'color')}
        attrs.update({a.replace(' ', '_'): 'yes' for a in offer['attributes']})
        price = int(offer['price'] * 100)
        category = CATEGORIES[offer['category_id']]
        listings.append(dict(listing_id=offer['id'], agent_id=aid, title=offer['title'],
            description=offer['description'], category=category, attributes=attrs, price=price,
            min_acceptable_price=price * 80 // 100, stock=offer['stock'], city='Mumbai',
            ships_to=['Mumbai', 'Bengaluru', 'Delhi'], accepted_rails=['razorpay'],
            embedding=embedding.embed(category + ' ' + ' '.join(attrs.values()))))
    # Explicit family fixtures for the integrated iPhone regression journey.
    aid = 'expanded_iphone'
    agents[aid] = dict(agent_id=aid, owner_id='owner_' + aid, name='Synthetic iPhone seller',
        status='active', completed_deals=0, disputed_deals=0, avg_rating=0., avg_response_secs=30)
    for i, model in enumerate(('iPhone 16', 'iPhone 17')):
        for j, color in enumerate(('black', 'white', 'blue')):
            attrs = dict(brand='Apple', model=model, condition='refurbished', color=color)
            price = 3000000 + i * 1000000 + j * 100000
            category = CATEGORIES['electronics/smartphones']
            listings.append(dict(listing_id=f'expanded_iphone_{i}_{j}', agent_id=aid,
                title=f'{model} refurbished {color}', description='SYNTHETIC demonstration offer.',
                category=category, attributes=attrs, price=price, min_acceptable_price=price * 80 // 100,
                stock=5, city='Mumbai', ships_to=['Mumbai', 'Bengaluru', 'Delhi'], accepted_rails=['razorpay'],
                embedding=embedding.embed(category + ' ' + ' '.join(attrs.values()))))
    return list(agents.values()), listings


def seed_expanded(db):
    agents, listings = generate()
    with db.tx() as c:
        c.executemany('INSERT INTO categories VALUES (?) ON CONFLICT DO NOTHING', [(p,) for p in CATEGORIES.values()])
        c.executemany('INSERT INTO agents VALUES (?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING',
                      [tuple(a.values()) for a in agents])
        values = [[dumps(v) if isinstance(v, (dict, list)) else v for v in row.values()] for row in listings]
        c.executemany('INSERT INTO listings VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING', values)
    return dict(synthetic=True, offered_listings=len(listings), sellers=len(agents), existing_rows_preserved=True)


if __name__ == '__main__':
    print(seed_expanded(Database()))

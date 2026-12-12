"""Create 3-4 demo sellers (catalogs, private floors, personas, sandbox Connect accounts). Safe to re-run.

  PYTHONPATH=.:agentic_commerce python scripts/stripe/seed_sellers.py

Refuses anything but an sk_test_ STRIPE_SECRET_KEY (see marketplace.payments.stripe_client). Nothing is
ever deleted: existing agents and listings are left as they are, missing ones are added, and the Connect
account is created once per seller (Stripe idempotency key ``acct:{seller_id}`` plus the durable stripe_objects row).
Sugar Rush Bakery is seeded on probation (unproven), so the registry does not verify it.

Connect accounts are created only in Connect payout mode (SCOUT_PAYOUT_MODE=connect). In ledger mode (the default)
the sellers, catalogs and personas are seeded but no Stripe account is created, and the script says so.
"""
from __future__ import annotations

import sys
from datetime import datetime, timezone

from marketplace.business import PERSONA_KIND, clean_text, listing_id_for, PERSONA_MAX
from marketplace.db import dumps, event

CITY = 'Bengaluru'
SELLERS = {
    # seller_id: (name, owner_id, status, persona)
    'crumbs': ('Crumbs & Co.', 'owner-crumbs', 'active',
               'Warm neighbourhood baker. Friendly, a little chatty, proud of fresh eggless cakes.'),
    'sugar-rush': ('Sugar Rush Bakery', 'owner-sugar-rush', 'probation',
                   'Bubbly and fast. Loves a deal, always mentions same-day delivery.'),
    'loaf-lane': ('Loaf Lane Patisserie', 'owner-loaf-lane', 'active',
                  'Calm and precise French-style patissier. Polite, never pushy.'),
    'tandoor-treats': ('Tandoor Treats', 'owner-tandoor-treats', 'active',
                       'Family-run sweet shop. Generous with festival offers, speaks plainly.'),
}
# seller_id: [(title, category, price paise, private floor paise, stock)]
CATALOGS = {
    'crumbs': [('Chocolate truffle cake (1 kg)', 'food.bakery.cakes', 240000, 195000, 20),
               ('Red velvet cake (1 kg)', 'food.bakery.cakes', 260000, 210000, 15),
               ('Black forest cake (1 kg)', 'food.bakery.cakes', 220000, 180000, 15)],
    'sugar-rush': [('Chocolate cake (1 kg)', 'food.bakery.cakes', 200000, 160000, 20)],
    'loaf-lane': [('Fruit tart box of 6', 'food.bakery.cakes', 180000, 140000, 12),
                  ('Opera cake (1 kg)', 'food.bakery.cakes', 320000, 260000, 6)],
    'tandoor-treats': [('Kaju katli (500 g)', 'food.bakery.cakes', 90000, 70000, 40),
                       ('Motichoor ladoo (1 kg)', 'food.bakery.cakes', 85000, 65000, 30)],
}


def seed_sellers(db, client, *, payout_mode: str | None = None) -> dict[str, str | None]:
    """Idempotently seed the demo sellers; returns ``{seller_id: stripe_account_id}`` (None in ledger mode, where no
    Stripe account is created)."""
    from marketplace.payments.connect import ensure_connected_account
    from marketplace.payments.payouts import payout_mode as resolve
    ledger = resolve({'SCOUT_PAYOUT_MODE': payout_mode} if payout_mode else None) == 'ledger'
    from marketplace.providers import MockEmbeddingProvider
    embedding = MockEmbeddingProvider()
    with db.tx() as c:
        c.execute('INSERT INTO categories VALUES (?) ON CONFLICT DO NOTHING', ('food.bakery.cakes',))
        for seller_id, (name, owner, status, persona) in SELLERS.items():
            c.execute('INSERT INTO agents VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(agent_id) DO NOTHING',
                      (seller_id, owner, name, status, 0, 0, 4.5, 30.0))
            # NOTE: every run resets Sugar Rush to probation (M0.1-2: unproven, never verified by the registry),
            # even if an operator promoted it since. Deliberate for the demo; deferred.
            if seller_id == 'sugar-rush':
                c.execute("UPDATE agents SET status='probation' WHERE agent_id=?", ('sugar-rush',))
            if not c.one("SELECT 1 AS x FROM events WHERE aggregate_id=? AND kind=?", (seller_id, PERSONA_KIND)):
                event(c, seller_id, PERSONA_KIND, {'persona': clean_text(persona, PERSONA_MAX), 'v': 1},
                      datetime.now(timezone.utc))
            if c.one('SELECT 1 AS x FROM listings WHERE agent_id=? LIMIT 1', (seller_id,)):
                continue  # already has a catalog (e.g. the simulated cake shops): never touched or duplicated
            for title, category, price, floor, stock in CATALOGS[seller_id]:
                listing_id = listing_id_for(seller_id, title, category)
                c.execute('INSERT INTO listings VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(listing_id) DO NOTHING',
                          (listing_id, seller_id, title, f'{title}. Sold by {name}.', category, dumps({'shop': name}),
                           price, floor, stock, CITY, dumps([CITY]), dumps(['crypto']),
                           dumps(embedding.embed(f'{category} {title}'))))
    if ledger:
        return {seller_id: None for seller_id in SELLERS}
    return {seller_id: ensure_connected_account(db, seller_id, client=client, task_id='seed') for seller_id in SELLERS}


def main(argv=None) -> int:
    from marketplace.db import Database
    from marketplace.payments.stripe_client import stripe_client
    client = stripe_client()  # raises before any database or network use unless the key is sk_test_
    from marketplace.payments.payouts import payout_mode
    if payout_mode() == 'ledger':
        print('Payout mode is ledger: no Stripe accounts are created. Scout records each seller\'s earnings in its '
              'ledger. Set SCOUT_PAYOUT_MODE=connect for Connect accounts.')
    for seller_id, account_id in seed_sellers(Database(), client).items():
        print(f'{seller_id}: {account_id or "ledger payee (no Stripe account)"}')
    return 0


if __name__ == '__main__':
    sys.exit(main())

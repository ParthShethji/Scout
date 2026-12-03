"""Public marketplace inventory adapter. No standalone CSV or seller floors escape."""
from datetime import timedelta

from commerce.discovery.contracts import DiscoveryOffer, now
from commerce.discovery.providers import ProviderError
from marketplace.db import loads


class MarketplaceProvider:
    provider_id = 'p2p'
    tier = 'p2p'
    concurrency = 4

    def __init__(self, db):
        self.db = db

    def _rows(self, request, product_id=None):
        # Parameterized conditions; no model-selected SQL or arbitrary tools.
        query = """SELECT l.listing_id,l.agent_id,l.title,l.category,l.attributes,l.price,
                   l.stock,l.ships_to,l.city,a.owner_id FROM listings l
                   JOIN agents a ON a.agent_id=l.agent_id WHERE a.status='active'"""
        params = []
        if product_id:
            query += ' AND l.listing_id=%s'
            params.append(product_id)
        if request.category:
            query += ' AND l.category=%s::ltree'
            params.append(request.category)
        # No price/rail authorization is required to discover public inventory.
        with self.db.connect() as connection:
            rows = connection.execute(query, params).fetchall()
        return rows

    def _offer(self, row, request):
        attrs = loads(row['attributes'])
        return DiscoveryOffer(provider_id=self.provider_id, tier=self.tier,
            product_id=row['listing_id'], seller_id=row['agent_id'], title=row['title'],
            category=str(row['category']), attributes={str(k): str(v) for k, v in attrs.items()},
            available_quantity=row['stock'], unit_price_paise=row['price'],
            # The legacy schema has no authoritative fee component. Do not infer zero.
            group_fee_paise=None, serviceable=request.location in loads(row['ships_to']) if request.location else None,
            location=request.location, expires_at=now() + timedelta(seconds=60),
            warnings=['Delivery charges are not supplied by the marketplace inventory schema'])

    async def search(self, owner, request):
        import asyncio
        rows = await asyncio.to_thread(self._rows, request)
        return [self._offer(row, request) for row in rows]

    async def refresh(self, owner, request, offer):
        import asyncio
        rows = await asyncio.to_thread(self._rows, request, offer.product_id)
        if not rows:
            raise ProviderError('unavailable')
        return self._offer(rows[0], request)

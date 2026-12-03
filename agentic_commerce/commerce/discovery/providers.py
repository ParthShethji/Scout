from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Protocol

from .contracts import DiscoveryOffer, ProductRequest, now


class ProviderError(Exception):
    def __init__(self, code, transient=False):
        self.code, self.transient = code, transient
        super().__init__(code)


class Provider(Protocol):
    provider_id: str
    tier: str
    concurrency: int

    async def search(self, owner: str, request: ProductRequest) -> list[DiscoveryOffer]: ...
    async def refresh(self, owner: str, request: ProductRequest, offer: DiscoveryOffer) -> DiscoveryOffer: ...


class UnavailableProvider:
    concurrency = 1

    def __init__(self, provider_id, tier, reason='unconfigured'):
        self.provider_id, self.tier, self.reason = provider_id, tier, reason

    async def search(self, owner, request):
        raise ProviderError(self.reason)

    async def refresh(self, owner, request, offer):
        raise ProviderError(self.reason)


class FixtureProvider:
    """Explicit simulation only; never installed in the production registry."""
    concurrency = 4

    def __init__(self, provider_id, tier, products, delay=0):
        self.provider_id, self.tier, self.products, self.delay = provider_id, tier, products, delay
        self.calls = []

    async def search(self, owner, request):
        self.calls.append((owner, request.model_dump()))
        await asyncio.sleep(self.delay)
        return [DiscoveryOffer(provider_id=self.provider_id, tier=self.tier,
            observed_at=now(), expires_at=now() + timedelta(seconds=60),
            location=request.location, serviceable=bool(request.location), **p) for p in self.products]

    async def refresh(self, owner, request, offer):
        rows = await self.search(owner, request)
        for row in rows:
            if (row.product_id, row.variant_id) == (offer.product_id, offer.variant_id):
                return row
        raise ProviderError('unavailable')


def demo_providers():
    return [FixtureProvider('demo-groceries', 'quick_commerce', [
        dict(product_id='milk', title='Milk carton 500 ml', pack_size='500', pack_unit='ml',
             available_quantity=10, unit_price_paise=3000, group_fee_paise=2000),
        dict(product_id='bread', title='Bread loaf', available_quantity=5,
             unit_price_paise=4500, group_fee_paise=2000)]),
        FixtureProvider('demo-p2p', 'p2p', [dict(product_id='phone', title='Refurbished iPhone 15',
            attributes={'condition': 'refurbished', 'brand': 'Apple', 'product_family': 'iPhone', 'model': 'iPhone 15'}, seller_id='demo-seller',
            available_quantity=1, unit_price_paise=4500000, group_fee_paise=0)])]

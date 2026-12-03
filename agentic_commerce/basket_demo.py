"""Shared-core, zero-model mixed-platform demonstration; synthetic offers only."""
import asyncio
import json

from commerce.discovery import Coordinator, LineRequest
from commerce.discovery.providers import demo_providers


async def main():
    coordinator = Coordinator(demo_providers())
    requests = [LineRequest(text='milk', quantity=2, pack_size=500, pack_unit='ml', location='Mumbai'),
                LineRequest(text='bread', location='Mumbai'),
                LineRequest(text='refurbished iPhone', filters={'condition': 'refurbished'}, location='Mumbai')]
    results = await asyncio.gather(*(coordinator.discover('fixture-owner', r) for r in requests))
    return [dict(request=r.text, **out.model_dump(mode='json')) for r, out in zip(requests, results)]


if __name__ == '__main__':
    print(json.dumps(asyncio.run(main()), indent=2))

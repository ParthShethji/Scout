"""Deterministic quote comparison; arrival time is deliberately excluded."""
import random

def compare_quotes(eligible, seed):
    # Sorting before shuffling makes even the seeded tie outcome independent of arrival order.
    rows=sorted(eligible,key=lambda pair:pair[0]['listing_id'])
    random.Random(seed).shuffle(rows)
    return sorted(rows,key=lambda pair:(pair[1].price,pair[1].delivery_days))

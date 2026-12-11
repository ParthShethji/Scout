"""Create the billing meters and prices in the Stripe sandbox. Safe to re-run; never deletes anything.

  PYTHONPATH=.:agentic_commerce python scripts/stripe/bootstrap_billing.py

Refuses anything but an sk_test_ STRIPE_SECRET_KEY. Prints ids for .env.
"""
from __future__ import annotations

import os
import sys

TASK_ID = 'S4'


def _data(res):
    return res['data'] if isinstance(res, dict) else res.data


def _get(o, k):
    return o[k] if isinstance(o, dict) else getattr(o, k)


def bootstrap(client) -> dict:
    from marketplace.payments.billing import CREDIT_PACKS, METER_EVENTS, PLUS_CENTS, PLUS_OVERAGE_LOOKUP
    from marketplace.payments.stripe_client import SCOUT_ENV
    meta = {'scout_env': SCOUT_ENV, 'task_id': TASK_ID}
    existing = {_get(m, 'event_name'): _get(m, 'id') for m in _data(client.v1.billing.meters.list(params={'limit': 100}))}
    meters = {}
    for name in METER_EVENTS:
        meters[name] = existing.get(name) or _get(client.v1.billing.meters.create(params={
            'display_name': f'Scout {name}', 'event_name': name, 'default_aggregation': {'formula': 'sum'},
            'customer_mapping': {'event_payload_key': 'stripe_customer_id', 'type': 'by_id'},
            'value_settings': {'event_payload_key': 'value'}}), 'id')

    def ensure_price(lookup, params):
        found = _data(client.v1.prices.list(params={'lookup_keys': [lookup], 'limit': 1}))
        if found:
            return _get(found[0], 'id')
        return _get(client.v1.prices.create(params={**params, 'lookup_key': lookup, 'currency': 'usd', 'metadata': meta}), 'id')

    prices = {}
    for pack, spec in CREDIT_PACKS.items():
        prices[f'credits_{pack}'] = ensure_price(f'scout_credits_{pack}', {
            'unit_amount': spec['cents'], 'product_data': {'name': spec['name'], 'metadata': meta}})
    prices['plus_monthly'] = ensure_price('scout_plus_monthly', {
        'unit_amount': PLUS_CENTS, 'recurring': {'interval': 'month'}, 'product_data': {'name': 'Scout Plus', 'metadata': meta}})
    # First 1,000 agent actions per month are included, then 1 cent each.
    prices['plus_overage'] = ensure_price(PLUS_OVERAGE_LOOKUP, {
        'billing_scheme': 'tiered', 'tiers_mode': 'graduated',
        'tiers': [{'up_to': 1000, 'unit_amount': 0}, {'up_to': 'inf', 'unit_amount': 1}],
        'recurring': {'interval': 'month', 'usage_type': 'metered', 'meter': meters['consumer_search']},
        'product_data': {'name': 'Scout Plus agent actions', 'metadata': meta}})
    return {'meters': meters, 'prices': prices}


def main(env=os.environ) -> int:
    from marketplace.payments.stripe_client import stripe_client
    result = bootstrap(stripe_client(env))
    for name, mid in result['meters'].items():
        print(f'meter {name}: {mid}')
    for name, pid in result['prices'].items():
        print(f'STRIPE_PRICE_{name.upper()}={pid}')
    return 0


if __name__ == '__main__':
    sys.exit(main())

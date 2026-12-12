"""Stripe client guard: sandbox keys only."""
from __future__ import annotations

import os

import stripe

SCOUT_ENV = 'hackathon-sandbox'
TIMEOUT_SECONDS = 10  # a hung Stripe call must not hold a payment transaction (and its lock) for long


def stripe_client(env=os.environ) -> stripe.StripeClient:
    key = (env.get('STRIPE_SECRET_KEY') or '').strip()
    if not key:
        raise RuntimeError('STRIPE_SECRET_KEY must be a sandbox sk_test_ key')
    if not key.startswith('sk_test_'):
        raise RuntimeError('Stripe live keys are refused')
    return stripe.StripeClient(key, max_network_retries=1,
                               http_client=stripe.new_default_http_client(timeout=TIMEOUT_SECONDS))

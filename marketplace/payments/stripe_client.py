"""Stripe client guard: sandbox keys only."""
from __future__ import annotations

import os

import stripe

SCOUT_ENV = 'hackathon-sandbox'


def stripe_client(env=os.environ) -> stripe.StripeClient:
    key = (env.get('STRIPE_SECRET_KEY') or '').strip()
    if not key:
        raise RuntimeError('STRIPE_SECRET_KEY must be a sandbox sk_test_ key')
    if not key.startswith('sk_test_'):
        raise RuntimeError('Stripe live keys are refused')
    return stripe.StripeClient(key)

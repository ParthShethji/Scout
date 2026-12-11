"""Create the store stand-in payees in the Stripe sandbox. Safe to re-run; never deletes anything.

  PYTHONPATH=.:agentic_commerce python scripts/stripe/seed_payees.py

Refuses anything but an sk_test_ STRIPE_SECRET_KEY (see marketplace.payments.stripe_client).
"""
from __future__ import annotations

import sys


def main(argv=None) -> int:
    from marketplace.db import Database
    from marketplace.payments.settlement_stripe import seed_payees
    from marketplace.payments.stripe_client import stripe_client
    client = stripe_client()  # raises before any database or network use unless the key is sk_test_
    for provider, account_id in seed_payees(Database(), client).items():
        print(f'{provider}: {account_id}')
    return 0


if __name__ == '__main__':
    sys.exit(main())

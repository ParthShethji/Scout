"""Create the store stand-in payees in the Stripe sandbox. Safe to re-run; never deletes anything.

Connect payout mode only (SCOUT_PAYOUT_MODE=connect). In ledger mode (the default) Scout keeps each store's share in
its own ledger, so this script creates no Stripe accounts and says so.

  PYTHONPATH=.:agentic_commerce python scripts/stripe/seed_payees.py

Refuses anything but an sk_test_ STRIPE_SECRET_KEY (see marketplace.payments.stripe_client).
"""
from __future__ import annotations

import sys


def main(argv=None) -> int:
    from marketplace.payments.payouts import payout_mode
    from marketplace.payments.stripe_client import stripe_client
    client = stripe_client()  # raises before any database or network use unless the key is sk_test_
    if payout_mode() == 'ledger':
        print('Payout mode is ledger: no Stripe accounts are created. Scout records each store\'s share in its '
              'ledger (stripe_objects kind payout). Set SCOUT_PAYOUT_MODE=connect for Connect stand-ins.')
        return 0
    from marketplace.db import Database
    from marketplace.payments.settlement_stripe import seed_payees
    for provider, account_id in seed_payees(Database(), client).items():
        print(f'{provider}: {account_id}')
    return 0


if __name__ == '__main__':
    sys.exit(main())

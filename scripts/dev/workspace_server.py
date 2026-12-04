"""Run the task workspace API on a fresh, isolated database schema (dropped on exit).

  set -a; . ./.env; set +a
  SCOUT_ZEPTO_FAKE=1 SCOUT_INR_PER_USDC=85 SCOUT_USDC_DEMO_SCALE=0.01 \
    PYTHONPATH=.:agentic_commerce python scripts/dev/workspace_server.py [--port 8000]

Every start is a clean state: seeded marketplace, cake shops and the onboarded demo buyer
(`buyer-onboarding-demo`). Settlement stays the mock ledger unless SCOUT_SETTLEMENT=hedera is set.
The application schema is never touched.
"""
from __future__ import annotations

import argparse

import uvicorn

from marketplace.api import create_app
from marketplace.db import isolated_database
from marketplace.onboarding import DEMO_BUYER_ID, OnboardingService, seed_demo_user
from marketplace.seed import seed
from marketplace.sellers.seed import seed_cake_shops


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument('--port', type=int, default=8000)
    args = parser.parse_args()
    with isolated_database() as db:
        seed(db); seed_cake_shops(db)
        seed_demo_user(OnboardingService(db))
        print(f'workspace API on :{args.port} · schema {db.schema} · buyer {DEMO_BUYER_ID}', flush=True)
        uvicorn.run(create_app(db=db), host='127.0.0.1', port=args.port, log_level='warning')


if __name__ == '__main__':
    main()

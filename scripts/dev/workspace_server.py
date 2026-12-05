"""Run the task workspace API on a fresh, isolated database schema (dropped on exit).

  set -a; . ./.env; set +a
  SCOUT_ZEPTO_FAKE=1 SCOUT_INR_PER_USDC=85 SCOUT_USDC_DEMO_SCALE=0.01 \
    PYTHONPATH=.:agentic_commerce python scripts/dev/workspace_server.py [--port 8000] [--live]

Every start is a clean state: seeded marketplace, cake shops and the onboarded demo buyer
(`buyer-onboarding-demo`). The application schema is never touched.

Default: mock ledger, quotes asked directly, no HCS. ``--live`` (Hedera testnet, spends testnet USDC):
  * cake escrow holds / releases / refunds on Hedera (SCOUT_SETTLEMENT=hedera),
    with an on-chain over-cap probe before each hold (SCOUT_ESCROW_CAP_PROBE=1, gas only);
  * each seller quote is bought over x402 by HEDERA_X402_PAYER (0.01 USDC each);
  * live ERC-8004 identity checks and seller feedback after release;
  * a background worker mirrors public audit events to the HCS topic so the timeline gets HCS links.
Zepto stays the in-process demo store unless SCOUT_ZEPTO_FAKE is unset; real orders are never placed here.
"""
from __future__ import annotations

import argparse
import os
import threading
from datetime import datetime, timezone

import uvicorn

from marketplace.api import create_app
from marketplace.db import isolated_database
from marketplace.onboarding import DEMO_BUYER_ID, OnboardingService, seed_demo_user
from marketplace.seed import seed
from marketplace.sellers.seed import seed_cake_shops

LIVE_ENV = {'SCOUT_LIVE_HEDERA': '1', 'SCOUT_SETTLEMENT': 'hedera', 'SCOUT_LIVE_HEDERA_WRITE': 'settlement',
            'SCOUT_ESCROW_CAP_PROBE': '1',
            # live identity reads + an x402 payment per quote take several seconds; the default 2 s
            # sealed window would close before the paid quote arrives ("Quote deadline passed")
            'SCOUT_TASK_QUOTE_WINDOW_SECONDS': '30'}


def live_task_options(db) -> dict:
    """x402 quote buying against this server's own seller routes, in process (as in party_e2e)."""
    from fastapi.testclient import TestClient

    from marketplace.onchain.escrow_config import account_from_env
    from marketplace.x402.client import HederaX402Payer, x402_quote_fetcher
    sellers = TestClient(create_app(db=db))
    return {'quote_fetcher': x402_quote_fetcher('http://scout.local', HederaX402Payer(account_from_env('HEDERA_X402_PAYER')),
                                                http=sellers)}


def start_hcs_worker(db, stop: threading.Event, every: float = 5.0) -> threading.Thread:
    """Mirror pending public events to HCS every few seconds (idempotent; see marketplace/hcs_mirror.py)."""
    from marketplace.hcs_mirror import mirror_events
    from marketplace.onchain.escrow_config import account_from_env
    from marketplace.onchain.hcs import HederaHcsClient, load_topic

    def run():
        topic = load_topic()
        client = HederaHcsClient(topic, account_from_env('HEDERA_OPERATOR'))
        try:
            while not stop.is_set():
                try:
                    counts = mirror_events(db, client, lambda: datetime.now(timezone.utc), topic, limit=50)
                    if counts['sent'] or counts['failed']:
                        print(f'hcs mirror: {counts}', flush=True)
                except Exception as exc:  # class only: messages may echo event content
                    print(f'hcs mirror failed: {type(exc).__name__}', flush=True)
                stop.wait(every)
        finally:
            client.close()

    thread = threading.Thread(target=run, name='hcs-mirror', daemon=True)
    thread.start()
    return thread


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument('--port', type=int, default=8000)
    parser.add_argument('--live', action='store_true', help='Hedera testnet settlement, x402 quotes and HCS mirroring')
    args = parser.parse_args()
    if args.live:
        os.environ.update(LIVE_ENV)
    with isolated_database() as db:
        seed(db); seed_cake_shops(db)
        seed_demo_user(OnboardingService(db))
        options = live_task_options(db) if args.live else None
        stop = threading.Event()
        if args.live:
            start_hcs_worker(db, stop)
        mode = 'LIVE Hedera testnet' if args.live else 'mock ledger'
        print(f'workspace API on :{args.port} · {mode} · schema {db.schema} · buyer {DEMO_BUYER_ID}', flush=True)
        try:
            uvicorn.run(create_app(db=db, task_options=options), host='127.0.0.1', port=args.port, log_level='warning')
        finally:
            stop.set()


if __name__ == '__main__':
    main()

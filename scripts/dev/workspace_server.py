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

``--demo-schema scout_demo`` keeps state between restarts in that schema (created once, never dropped; the
application schema ``marketplace`` is refused). Use it for the real Zepto cart: with SCOUT_ZEPTO_FAKE unset and
the settings from scripts/dev/zepto_demo_setup.py, the server also serves the Zepto sign-in and address routes
(/api/basket/...); with --link-demo-basket the demo buyer is linked to that basket owner, so tasks fill your
real Zepto cart.
Zepto stays in test mode: order and payment tools are unreachable.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import threading
from datetime import datetime, timezone

import uvicorn

from marketplace.api import create_app
from marketplace.db import Database, isolated_database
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


@contextlib.contextmanager
def demo_database(schema: str):
    """A persistent scratch schema for demos: created and initialised once, never dropped."""
    if schema == 'marketplace' or not re.fullmatch(r'scout_demo[a-z0-9_]*', schema):
        raise SystemExit('--demo-schema must start with scout_demo (the application schema is never used)')
    import hashlib
    from psycopg import sql
    # marketplace.db only accepts marketplace_test_<32 hex>: derive a stable name from the demo label.
    schema = 'marketplace_test_' + hashlib.md5(schema.encode()).hexdigest()
    db = Database(schema=schema)
    with db.connect() as raw:
        fresh = raw.execute('SELECT 1 FROM information_schema.schemata WHERE schema_name=%s', (schema,)).fetchone() is None
        if fresh:
            raw.execute(sql.SQL('CREATE SCHEMA {}').format(sql.Identifier(schema)))
    if fresh:
        db.initialize()
    yield db


def mount_zepto_basket(app, db) -> bool:
    """Serve the basket's Zepto sign-in / address routes from this server (real Zepto only)."""
    if not (os.environ.get('BASKET_CONNECTION_KEY') and os.environ.get('ZEPTO_REDIRECT_URI')):
        return False
    from marketplace.basket_api import create_app as basket_app
    from marketplace.basket_repository import PostgresBasketRepository
    basket = basket_app(repository=PostgresBasketRepository(db), run_worker=False)
    app.router.routes.extend(r for r in basket.router.routes if getattr(r, 'path', '').startswith('/api/basket'))
    return True


def serve_frontend(app) -> None:
    """Serve frontend/dist at / after every API route, so /api/* keeps precedence."""
    from pathlib import Path

    from fastapi.staticfiles import StaticFiles
    dist = Path(__file__).resolve().parents[2] / 'frontend' / 'dist'
    if not dist.is_dir():
        raise SystemExit('frontend/dist is missing: run npm ci && npm run build in frontend/ first')
    app.mount('/', StaticFiles(directory=dist, html=True), name='frontend')


def require_site_password(app, password: str) -> None:
    """HTTP Basic auth on every route except the health probe (any username, this password).

    The task and approval routes have no per-user auth, so a public host with live keys
    must not be open to anyone holding the URL.
    """
    import base64
    import hmac

    from starlette.responses import PlainTextResponse

    @app.middleware('http')
    async def gate(request, call_next):
        if request.url.path == '/api/health':
            return await call_next(request)
        header = request.headers.get('authorization', '')
        supplied = ''
        if header.startswith('Basic '):
            try:
                supplied = base64.b64decode(header[6:]).decode().partition(':')[2]
            except Exception:
                supplied = ''
        if hmac.compare_digest(supplied.encode(), password.encode()):
            return await call_next(request)
        return PlainTextResponse('Password required', status_code=401,
                                 headers={'WWW-Authenticate': 'Basic realm="Scout"'})


def link_demo_basket(db) -> None:
    owners = json.loads(os.environ.get('BASKET_TOKEN_OWNERS') or '{}')
    if len(set(owners.values())) == 1:
        owner = next(iter(owners.values()))
        with contextlib.suppress(Exception):
            OnboardingService(db).link_basket(DEMO_BUYER_ID, owner)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument('--port', type=int, default=8000)
    parser.add_argument('--host', default='127.0.0.1', help='bind address (0.0.0.0 on a hosting platform)')
    parser.add_argument('--serve-frontend', action='store_true',
                        help='also serve the built frontend (frontend/dist) from this process')
    parser.add_argument('--live', action='store_true', help='Hedera testnet settlement, x402 quotes and HCS mirroring')
    parser.add_argument('--demo-schema', help='persistent schema (scout_demo...) instead of a fresh one per start')
    parser.add_argument('--link-demo-basket', action='store_true',
                        help='explicitly link the demo buyer to the single basket owner in BASKET_TOKEN_OWNERS')
    args = parser.parse_args()
    if args.live:
        os.environ.update(LIVE_ENV)
    real_zepto = os.environ.get('SCOUT_ZEPTO_FAKE') != '1'
    with (demo_database(args.demo_schema) if args.demo_schema else isolated_database()) as db:
        seed(db); seed_cake_shops(db)
        seed_demo_user(OnboardingService(db))
        options = live_task_options(db) if args.live else None
        stop = threading.Event()
        if args.live:
            start_hcs_worker(db, stop)
        mode = 'LIVE Hedera testnet' if args.live else 'mock ledger'
        app = create_app(db=db, task_options=options)
        zepto = 'demo store'
        if real_zepto:
            zepto = 'real Zepto (test mode)' if mount_zepto_basket(app, db) else 'real Zepto NOT configured'
            if args.link_demo_basket:
                link_demo_basket(db)
        if os.environ.get('SCOUT_SITE_PASSWORD'):
            require_site_password(app, os.environ['SCOUT_SITE_PASSWORD'])
        elif args.live and args.host != '127.0.0.1':
            raise SystemExit('--live on a public host needs SCOUT_SITE_PASSWORD (routes have no per-user auth)')
        if args.serve_frontend:
            serve_frontend(app)
        print(f'workspace API on {args.host}:{args.port} · {mode} · {zepto} · schema {db.schema} · buyer {DEMO_BUYER_ID}', flush=True)
        try:
            uvicorn.run(app, host=args.host, port=args.port, log_level='warning')
        finally:
            stop.set()


if __name__ == '__main__':
    main()

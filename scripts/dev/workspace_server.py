"""Run the task workspace API on a fresh, isolated database schema (dropped on exit).

  set -a; . ./.env; set +a
  SCOUT_ZEPTO_FAKE=1 PYTHONPATH=.:agentic_commerce python scripts/dev/workspace_server.py [--port 8000]

Every start is a clean state: seeded marketplace, cake shops and the onboarded demo buyer
(`buyer-onboarding-demo`). The application schema is never touched.

Settlement uses the mock ledger.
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

import uvicorn

from marketplace.api import create_app
from marketplace.db import Database, isolated_database
from marketplace.onboarding import DEMO_BUYER_ID, OnboardingService, seed_demo_user
from marketplace.seed import seed
from marketplace.sellers.seed import seed_cake_shops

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
    parser.add_argument('--demo-schema', help='persistent schema (scout_demo...) instead of a fresh one per start')
    parser.add_argument('--link-demo-basket', action='store_true',
                        help='explicitly link the demo buyer to the single basket owner in BASKET_TOKEN_OWNERS')
    args = parser.parse_args()
    real_zepto = os.environ.get('SCOUT_ZEPTO_FAKE') != '1'
    with (demo_database(args.demo_schema) if args.demo_schema else isolated_database()) as db:
        seed(db); seed_cake_shops(db)
        seed_demo_user(OnboardingService(db))
        mode = 'mock ledger'
        app = create_app(db=db)
        zepto = 'demo store'
        if real_zepto:
            zepto = 'real Zepto (test mode)' if mount_zepto_basket(app, db) else 'real Zepto NOT configured'
            if args.link_demo_basket:
                link_demo_basket(db)
        if args.serve_frontend:
            serve_frontend(app)
        # Price/restock watchers: a daemon thread every SCOUT_WATCH_INTERVAL_SECONDS (default 600); only on the v2 flow.
        from marketplace.watchers import start_scheduler
        from marketplace.watchers_api import build_service
        start_scheduler(build_service(db))
        print(f'workspace API on {args.host}:{args.port} · {mode} · {zepto} · schema {db.schema} · buyer {DEMO_BUYER_ID}', flush=True)
        uvicorn.run(app, host=args.host, port=args.port, log_level='warning')


if __name__ == '__main__':
    main()

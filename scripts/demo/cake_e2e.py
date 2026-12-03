"""Day 2 end-to-end cake flow on Hedera testnet (isolated database schema; real chain).

  set -a; . ./.env; set +a
  SCOUT_LIVE_HEDERA=1 SCOUT_SETTLEMENT=hedera SCOUT_INR_PER_USDC=85 SCOUT_USDC_DEMO_SCALE=0.01 \
    PYTHONPATH=.:agentic_commerce python scripts/demo/cake_e2e.py

Steps: need -> discovery (Sugar Rush rejected,
Crumbs verified live on ERC-8004) -> RFQ quote bought over x402 (0.01 USDC) -> ₹2,400 -> negotiate -> ₹2,050 -> escrow hold
(AuthCaptureEscrow authorize) -> confirm -> release (capture) -> every event mirrored to HCS.
Spends ~0.25 testnet USDC. Writes a summary to deployments/day2-e2e.json.
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi.testclient import TestClient

from marketplace.api import create_app
from marketplace.db import isolated_database, loads
from marketplace.hcs_mirror import delivery_status, mirror_events
from marketplace.models import NeedInput
from marketplace.onboarding import DEMO_BUYER_ID, OnboardingService, seed_demo_user
from marketplace.onchain.escrow_config import account_from_env
from marketplace.onchain.hcs import HederaHcsClient, load_topic
from marketplace.seed import seed
from marketplace.sellers.seed import CAKE_CATEGORY, seed_cake_shops
from marketplace.service import Marketplace
from marketplace.settlement import settlement_from_env
from marketplace.x402.client import HederaX402Payer, x402_quote_fetcher

IST = timezone(timedelta(hours=5, minutes=30))
OUT = Path(__file__).resolve().parents[2] / "deployments" / "day2-e2e.json"
REQUIRED = {"SCOUT_LIVE_HEDERA": "1", "SCOUT_SETTLEMENT": "hedera"}


def main() -> int:
    missing = [k for k, v in REQUIRED.items() if os.environ.get(k) != v] + \
              [k for k in ("SCOUT_INR_PER_USDC", "SCOUT_USDC_DEMO_SCALE") if not os.environ.get(k)]
    if missing:
        sys.exit(f"set {', '.join(missing)} (see docstring)")
    offset = [timedelta(0)]
    clock = lambda: datetime.now(timezone.utc) + offset[0]
    delivery = (datetime.now(IST) + timedelta(days=2)).date().isoformat()
    cake = {"flavour": "chocolate", "guests": 15, "eggless": True, "message": "Happy Birthday Riya",
            "delivery_date": delivery, "delivery_window": "16:00-18:00", "city": "Bengaluru"}
    summary: dict = {"ranAt": datetime.now(timezone.utc).isoformat(timespec="seconds"), "steps": []}
    log = lambda step, **data: (summary["steps"].append({"step": step, **data}), print(f"- {step}: {data}"))

    with isolated_database() as db:
        seed(db); seed_cake_shops(db)
        seed_demo_user(OnboardingService(db, clock=clock))
        # The buyer agent buys the seller's quote over x402 (0.01 USDC); the RFQ quote IS that paid quote.
        seller_api = TestClient(create_app(db=db))
        fetcher = x402_quote_fetcher("http://scout.local", HederaX402Payer(account_from_env("HEDERA_X402_PAYER")),
                                     http=seller_api)
        market = Marketplace(db, clock=clock, settlement=settlement_from_env(), quote_fetcher=fetcher)

        # 1. Discovery: identity checked live on the ERC-8004 registry.
        attrs = {k: str(cake[k]) for k in ("guests", "message", "delivery_date", "delivery_window")}
        need_id = market.create_need(NeedInput(
            buyer_id=DEMO_BUYER_ID, text="Custom birthday cake for the party", city="Bengaluru",
            category_path=CAKE_CATEGORY, attributes=attrs, local_only=True,
            hard_attributes={"eggless": "true", "flavour": "chocolate"},
            limits=dict(max_amount=300000, allowed_rails=["crypto"], expires_at=clock() + timedelta(days=3))))["need_id"]
        found = market.discovery(need_id)
        log("discovery", verified=[(r["listing_id"], r["identity"]["erc8004_agent_id"]) for r in found["rfq_candidates"]],
            rejected={r["listing_id"]: r["reasons"] for r in found["rejected_sellers"]})

        # 2. RFQ: paid x402 quote, then negotiation (default buyer policy).
        rfq = market.start_rfq(need_id, deadline_seconds=10, min_quotes=1)
        market.mock_quotes(rfq["rfq_id"]); offset[0] += timedelta(seconds=11)
        opened = market.unseal(rfq["rfq_id"])
        with db.tx() as c:
            paid = [loads(r["payload"]) for r in c.all("SELECT payload FROM events WHERE kind=?", ("quote.paid",))]
        log("x402 quote", quote=[q["offer"]["price"] for q in opened["quotes"]], payments=paid)
        thread_id = market.threads(rfq["rfq_id"])[0]["thread_id"]
        for _ in range(3):
            offset[0] += timedelta(seconds=1); market.negotiate(thread_id)
        msgs = sorted(market.threads(rfq["rfq_id"])[0]["messages"], key=lambda m: datetime.fromisoformat(m["created_at"]))
        log("negotiation", rounds=[(m["role"], m["offer"]["price"]) for m in msgs if m["offer"]])

        # 3. Escrow hold -> confirm delivery -> release, on Hedera.
        deal_id = market.accept(thread_id)["deal_id"]
        market.hold(deal_id); market.confirm(deal_id)
        deal = market.deal(deal_id)
        with db.tx() as c:
            chain = [{"operation": r["operation"], "amount_paise": r["amount"], "result": loads(r["result"])}
                     for r in c.all("SELECT * FROM settlement_operations WHERE deal_id=? ORDER BY created_at", (deal_id,))]
        log("settlement", deal_id=deal_id, state=deal["state"], amount_paise=deal["amount"],
            settlement_status=deal["settlement_status"], chain=chain)

        # 4. Mirror every audit event to the HCS topic.
        topic = load_topic()
        hcs = HederaHcsClient(topic, account_from_env("HEDERA_OPERATOR"))
        try:
            counts = mirror_events(db, hcs, clock, topic, limit=200)
        finally:
            hcs.close()
        with db.tx() as c:
            ids = [r["event_id"] for r in c.all("SELECT event_id FROM events WHERE kind NOT LIKE ?", ("hcs.%",))]
        delivered = delivery_status(db, ids)
        log("hcs", topic=topic, counts=counts, events=len(ids),
            delivered=sum(1 for d in delivered.values() if (d or {}).get("status") == "sent"))
        summary["hcsDeliveries"] = delivered

    OUT.write_text(json.dumps(summary, indent=2, default=str) + "\n")
    ok = deal["state"] == "RELEASED" and deal["amount"] == 205000 and not counts["failed"]
    print("PASSED" if ok else "FAILED", f"-> {OUT}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

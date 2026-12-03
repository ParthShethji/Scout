"""Day 3 end-to-end party flow on Hedera testnet (isolated database schema; real chain, Zepto double).

  set -a; . ./.env; set +a
  SCOUT_LIVE_HEDERA=1 SCOUT_SETTLEMENT=hedera SCOUT_INR_PER_USDC=85 SCOUT_USDC_DEMO_SCALE=0.01 \
    PYTHONPATH=.:agentic_commerce python scripts/demo/party_e2e.py

Steps: party request -> plan (cake via P2P, decorations via Zepto) -> cake quote bought over x402 (0.01 USDC)
-> negotiate to ₹2,050 -> Zepto cart filled against the HTTP double -> ONE approval covering both
-> escrow hold on testnet (authorize) + Zepto dry-run receipt (no order placed) -> dispute -> void, so the
buyer gets the USDC back -> every event mirrored to HCS. Spends ~0.01 testnet USDC plus gas.
Writes a summary to deployments/day3-e2e.json.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi.testclient import TestClient

from checks.test_d3_zepto_fill import party_setup
from marketplace.api import create_app
from marketplace.approvals import ApprovalRequired, ApprovalService
from marketplace.db import isolated_database, loads
from marketplace.hcs_mirror import delivery_status, mirror_events
from marketplace.models import NeedInput
from marketplace.onboarding import DEMO_BUYER_ID, OnboardingService, seed_demo_user
from marketplace.onchain.escrow_config import account_from_env
from marketplace.onchain.hcs import HederaHcsClient, load_topic
from marketplace.party_api import PartyService
from marketplace.party_checkout import PartyCheckout, zepto_lines
from marketplace.seed import seed
from marketplace.sellers.seed import CAKE_CATEGORY, seed_cake_shops
from marketplace.service import Marketplace
from marketplace.settlement import settlement_from_env
from marketplace.x402.client import HederaX402Payer, x402_quote_fetcher

OUT = Path(__file__).resolve().parents[2] / "deployments" / "day3-e2e.json"
REQUIRED = {"SCOUT_LIVE_HEDERA": "1", "SCOUT_SETTLEMENT": "hedera"}
REQUEST = "Riya's birthday party on Saturday for 15 guests in Bengaluru, with decorations and snacks"


def main() -> int:
    missing = [k for k, v in REQUIRED.items() if os.environ.get(k) != v] + \
              [k for k in ("SCOUT_INR_PER_USDC", "SCOUT_USDC_DEMO_SCALE") if not os.environ.get(k)]
    if missing:
        sys.exit(f"set {', '.join(missing)} (see docstring)")
    offset = [timedelta(0)]
    clock = lambda: datetime.now(timezone.utc) + offset[0]
    summary: dict = {"ranAt": datetime.now(timezone.utc).isoformat(timespec="seconds"), "steps": []}
    log = lambda step, **data: (summary["steps"].append({"step": step, **data}), print(f"- {step}: {data}"))

    with isolated_database() as db:
        seed(db); seed_cake_shops(db)
        seed_demo_user(OnboardingService(db, clock=clock))

        # 1. Plan: private budget shares stay in party.private; plan.created is public.
        plan = PartyService(db, clock).create(DEMO_BUYER_ID, REQUEST, honoree="Riya")
        log("plan", party_id=plan.party_id, planner=plan.planner,
            lines=[(l.kind, l.source_tier, [i.phrase for i in l.items]) for l in plan.lines])

        # 2. Cake: paid x402 quote, negotiation, deal (escrow hold is gated below).
        seller_api = TestClient(create_app(db=db))
        fetcher = x402_quote_fetcher("http://scout.local", HederaX402Payer(account_from_env("HEDERA_X402_PAYER")),
                                     http=seller_api)
        approvals = ApprovalService(db)
        market = Marketplace(db, clock=clock, settlement=settlement_from_env(), quote_fetcher=fetcher,
                             approvals=approvals)
        cake = plan.cake_request()
        attrs = {k: str(cake[k]) for k in ("guests", "message", "delivery_date", "delivery_window")}
        need_id = market.create_need(NeedInput(
            buyer_id=DEMO_BUYER_ID, text="Custom birthday cake for the party", city=plan.city,
            category_path=CAKE_CATEGORY, attributes=attrs, local_only=True,
            hard_attributes={"eggless": str(cake["eggless"]).lower(), "flavour": cake["flavour"]},
            limits=dict(max_amount=300000, allowed_rails=["crypto"], expires_at=clock() + timedelta(days=3))))["need_id"]
        rfq = market.start_rfq(need_id, deadline_seconds=10, min_quotes=1)
        market.mock_quotes(rfq["rfq_id"]); offset[0] += timedelta(seconds=11)
        opened = market.unseal(rfq["rfq_id"])
        thread_id = market.threads(rfq["rfq_id"])[0]["thread_id"]
        for _ in range(3):
            offset[0] += timedelta(seconds=1); market.negotiate(thread_id)
        deal_id = market.accept(thread_id)["deal_id"]
        with db.tx() as c:
            paid = [loads(r["payload"]) for r in c.all("SELECT payload FROM events WHERE kind=?", ("quote.paid",))]
        log("cake", quote=[q["offer"]["price"] for q in opened["quotes"]], deal_amount=market.deal(deal_id)["amount"],
            x402=paid)

        # 3. Zepto cart against the HTTP double (no live Zepto login used).
        _, double, cart, filler = party_setup()
        filled = asyncio.run(filler.fill("alice", zepto_lines(plan)))
        log("zepto cart", items=[(i["name"], i["quantity"]) for i in filled["items"]],
            subtotal_paise=filled["subtotal_paise"], misses=[m for l in filled["lines"] for m in l["misses"]])

        # 4. Nothing moves without an approval.
        checkout = PartyCheckout(market, approvals, clock)
        try:
            asyncio.run(checkout.execute(plan.party_id, deal_id, cart, "alice")); blocked = False
        except ApprovalRequired:
            blocked = True
        log("gate before approval", blocked=blocked, deal_state=market.deal(deal_id)["state"])

        # 5. One approval for both, then execute.
        live = asyncio.run(cart.view("alice"))
        req = checkout.request(plan.party_id, deal_id, live)
        approved = approvals.approve(req["request_id"], clock())
        log("approval", request_id=req["request_id"], mode=req["mode"], status=approved["status"],
            components=[(c["scope"], c["total_paise"]) for c in req["components"]])
        out = asyncio.run(checkout.execute(plan.party_id, deal_id, cart, "alice"))
        log("execute", cake=out["cake"], zepto={k: out["zepto"][k] for k in ("mode", "order_placed", "subtotal_paise")})

        # 6. Give the USDC back: dispute before delivery, refund = escrow void.
        market.dispute(deal_id); market.resolve(deal_id, "refund")
        deal = market.deal(deal_id)
        with db.tx() as c:
            chain = [{"operation": r["operation"], "amount_paise": r["amount"], "result": loads(r["result"])}
                     for r in c.all("SELECT * FROM settlement_operations WHERE deal_id=? ORDER BY created_at", (deal_id,))]
        log("settlement", deal_id=deal_id, state=deal["state"], settlement_status=deal["settlement_status"], chain=chain)

        # 7. Mirror to HCS.
        topic = load_topic()
        hcs = HederaHcsClient(topic, account_from_env("HEDERA_OPERATOR"))
        try:
            counts = mirror_events(db, hcs, clock, topic, limit=300)
        finally:
            hcs.close()
        with db.tx() as c:
            ids = [r["event_id"] for r in c.all("SELECT event_id FROM events WHERE kind NOT LIKE ?", ("hcs.%",))]
        delivered = delivery_status(db, ids)
        log("hcs", topic=topic, counts=counts,
            delivered=sum(1 for d in delivered.values() if (d or {}).get("status") == "sent"))

    OUT.write_text(json.dumps(summary, indent=2, default=str) + "\n")
    ok = blocked and out["zepto"]["order_placed"] is False and deal["state"] == "TIMEOUT" and not counts["failed"]
    print("PASSED" if ok else "FAILED", f"-> {OUT}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

"""Live x402 paid quote on Hedera TESTNET: the x402 payer pays 0.01 USDC per quote.

Runs the quote router in-process (stub quote provider unless ``--url`` points at
a running API) against the real Blocky402 facilitator. Hard cap: 3 quotes per run.

Usage: PYTHONPATH=.:agentic_commerce python scripts/hedera/x402_paid_quote.py [--count 1] [--url URL]
"""
from __future__ import annotations

import argparse
import json

from marketplace.onchain.allowance import token_balance
from marketplace.onchain.escrow_config import account_from_env, load_dotenv_if_present, require_testnet
from marketplace.x402 import HederaX402Payer, HttpFacilitator, create_x402_router, pay_and_fetch_quote

MAX_QUOTES = 3


def stub_quote(seller_id: str, request: dict) -> dict:
    return {"seller_id": seller_id, "item": request.get("item", "chocolate cake"), "price_inr": 2400,
            "stub": True, "note": "W2b stub provider; real cake shop quote wired at merge"}


def in_process_client():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    app = FastAPI()
    app.include_router(create_x402_router(stub_quote, facilitator=HttpFacilitator()))
    return TestClient(app, base_url="http://127.0.0.1:8000")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--count", type=int, default=1)
    parser.add_argument("--url", default="")
    args = parser.parse_args()
    if not 1 <= args.count <= MAX_QUOTES:
        parser.error(f"--count must be 1..{MAX_QUOTES}")
    load_dotenv_if_present()
    require_testnet()
    payer = HederaX402Payer(account_from_env("HEDERA_X402_PAYER"))
    print(f"Payer {payer.account_id} USDC units before: {token_balance(payer.account_id)}")
    http = None if args.url else in_process_client()
    url = args.url or "http://127.0.0.1:8000/x402/sellers/crumbs/quote"
    for _ in range(args.count):
        paid = pay_and_fetch_quote(url, {"item": "chocolate cake", "guests": 12, "eggless": True}, payer, http=http)
        print(json.dumps({"quote": paid.quote, "transaction_id": paid.transaction_id, "hashscan": paid.hashscan,
                          "amount_units": paid.amount_units}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""W2b live x402 checks against Blocky402 on Hedera TESTNET. Opt-in only.

  SCOUT_LIVE_HEDERA=1 pytest checks/test_d2_x402_live.py                       # read-only
  SCOUT_LIVE_HEDERA=1 SCOUT_LIVE_X402_PAY=1 pytest checks/test_d2_x402_live.py # also pays ONE 0.01 USDC quote
"""
from __future__ import annotations

import os
import time

import httpx
import pytest

pytestmark = pytest.mark.skipif(os.environ.get("SCOUT_LIVE_HEDERA") != "1",
                                reason="live Hedera testnet checks are opt-in (SCOUT_LIVE_HEDERA=1)")


def test_blocky402_supports_hedera_testnet_exact():
    from marketplace.x402.protocol import HttpFacilitator

    facilitator = HttpFacilitator()
    fee_payer = facilitator.fee_payer("hedera:testnet")
    assert fee_payer.startswith("0.0.")
    kinds = facilitator.supported()["kinds"]
    hedera = next(k for k in kinds if k["network"] == "hedera:testnet")
    assert hedera["scheme"] == "exact" and "cryptoTransfer" in hedera["extra"]["assetTransferMethods"]


def test_unpaid_quote_returns_402_live_requirements(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from marketplace.onchain.escrow_config import load_dotenv_if_present
    from marketplace.x402 import create_x402_router
    from marketplace.x402.protocol import HEADER_REQUIRED, decode_header

    load_dotenv_if_present()
    app = FastAPI()
    app.include_router(create_x402_router(lambda seller, body: {"stub": True}))
    response = TestClient(app).post("/x402/sellers/crumbs/quote", json={})
    assert response.status_code == 402
    [option] = decode_header(response.headers[HEADER_REQUIRED])["accepts"]
    assert option["payTo"] == os.environ["HEDERA_CAKESHOP_ID"] and option["amount"] == "10000"


@pytest.mark.skipif(os.environ.get("SCOUT_LIVE_X402_PAY") != "1", reason="spends 0.01 testnet USDC (SCOUT_LIVE_X402_PAY=1)")
def test_one_paid_quote_settles_on_testnet():
    from scripts.hedera.x402_paid_quote import in_process_client
    from marketplace.onchain.escrow_config import TESTNET_MIRROR_URL, account_from_env
    from marketplace.x402 import HederaX402Payer, pay_and_fetch_quote

    payer = HederaX402Payer(account_from_env("HEDERA_X402_PAYER"))
    paid = pay_and_fetch_quote("http://127.0.0.1:8000/x402/sellers/crumbs/quote", {"item": "cake"}, payer,
                               http=in_process_client())
    assert paid.quote["seller_id"] == "crumbs" and paid.amount_units == 10_000
    mirror_id = paid.hashscan.rsplit("/", 1)[1]
    for _ in range(10):
        response = httpx.get(f"{TESTNET_MIRROR_URL}/transactions/{mirror_id}", timeout=20)
        if response.status_code == 200:
            break
        time.sleep(3)
    tx = response.json()["transactions"][0]
    assert tx["result"] == "SUCCESS"
    moves = {(t["account"], t["amount"]) for t in tx["token_transfers"] if t["token_id"] == "0.0.429274"}
    assert moves == {(payer.account_id, -10_000), (os.environ["HEDERA_CAKESHOP_ID"], 10_000)}

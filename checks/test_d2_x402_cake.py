"""x402 quote route wired to the Crumbs & Co. menu: paid only when a quote is issued."""
import base64
from datetime import datetime, timezone
from functools import partial

from fastapi import FastAPI
from fastapi.testclient import TestClient

from marketplace.sellers import paid_quote_provider
from marketplace.sellers.verification import fake_verifier
from marketplace.x402.protocol import HEADER_SIGNATURE, encode_header, payment_requirements
from marketplace.x402.server import create_x402_router

FEE_PAYER, CAKESHOP, PAYER = "0.0.7162784", "0.0.11711201", "0.0.5555"
NOW = datetime(2026, 12, 3, 6, 30, tzinfo=timezone.utc)
DEMO = dict(flavour="chocolate", guests=15, eggless=True, message="Happy Birthday Riya",
            delivery_date="2026-12-05", delivery_window="16:00-18:00")


class Facilitator:
    def __init__(self):
        self.calls = []

    def fee_payer(self, network="hedera:testnet"):
        return FEE_PAYER

    def verify(self, payload, requirements):
        self.calls.append("verify")
        return {"isValid": True, "payer": PAYER}

    def settle(self, payload, requirements):
        self.calls.append("settle")
        return {"success": True, "transaction": f"{FEE_PAYER}@1796290000.000000001", "network": "hedera:testnet"}


def client(facilitator):
    provider = partial(paid_quote_provider, now=NOW, verifier=fake_verifier({206}))
    accounts = {"crumbs": CAKESHOP, "sugar-rush": CAKESHOP}.get
    app = FastAPI()
    app.include_router(create_x402_router(provider, seller_account=accounts, facilitator=facilitator))
    return TestClient(app)


def paid():
    payload = {"x402Version": 2, "accepted": payment_requirements("0.01", CAKESHOP, FEE_PAYER),
               "payload": {"transaction": base64.b64encode(b"signed").decode()}}
    return {HEADER_SIGNATURE: encode_header(payload)}


def test_demo_cake_quote_is_paid_and_priced_2400():
    facilitator = Facilitator()
    response = client(facilitator).post("/x402/sellers/crumbs/quote", json=DEMO, headers=paid())
    assert response.status_code == 200
    quote = response.json()["quote"]
    assert quote["status"] == "quoted" and quote["price_paise"] == 240000
    assert facilitator.calls == ["verify", "settle"]
    assert "1950" not in response.text and "195000" not in response.text


def test_refused_quote_is_422_and_never_charged():
    facilitator = Facilitator()
    response = client(facilitator).post("/x402/sellers/crumbs/quote",
                                        json={**DEMO, "flavour": "black forest"}, headers=paid())
    assert response.status_code == 422
    assert facilitator.calls == ["verify"]


def test_unregistered_seller_is_refused_without_charge():
    facilitator = Facilitator()
    response = client(facilitator).post("/x402/sellers/sugar-rush/quote", json=DEMO, headers=paid())
    assert response.status_code == 422
    assert "ERC-8004" in response.text
    assert facilitator.calls == ["verify"]

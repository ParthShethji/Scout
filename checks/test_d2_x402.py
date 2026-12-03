"""W2b x402 paid quotes: offline contract tests with a fake facilitator (no network)."""
from __future__ import annotations

import base64

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from marketplace.x402.client import pay_and_fetch_quote, select_requirement
from marketplace.x402.protocol import (HEADER_REQUIRED, HEADER_RESPONSE, HEADER_SIGNATURE, X402Error, decode_header,
                                       encode_header, hashscan_tx_url, payment_requirements)
from marketplace.x402.server import create_x402_router

FEE_PAYER, CAKESHOP, PAYER = "0.0.7162784", "0.0.11711201", "0.0.5555"
URL = "http://testserver/x402/sellers/crumbs/quote"


class FakeFacilitator:
    def __init__(self, valid=True, settle_ok=True):
        self.valid, self.settle_ok, self.calls = valid, settle_ok, []

    def fee_payer(self, network="hedera:testnet"):
        return FEE_PAYER

    def verify(self, payload, requirements):
        self.calls.append(("verify", payload, requirements))
        if not self.valid:
            return {"isValid": False, "invalidReason": "invalid_exact_hedera_payload_signature_invalid"}
        return {"isValid": True, "payer": PAYER}

    def settle(self, payload, requirements):
        self.calls.append(("settle", payload, requirements))
        if not self.settle_ok:
            return {"success": False, "errorReason": "insufficient_funds", "transaction": "", "network": "hedera:testnet"}
        return {"success": True, "transaction": f"{FEE_PAYER}@1796290000.000000001", "network": "hedera:testnet",
                "payer": FEE_PAYER}


class FakePayer:
    account_id = PAYER

    def __init__(self):
        self.signed = []

    def sign_payment(self, requirements):
        self.signed.append(requirements)
        return base64.b64encode(b"signed-transfer").decode()


def stub_provider(seller_id, request):
    if request.get("guests") == -1:
        raise ValueError("guests must be positive")
    return {"seller_id": seller_id, "price_inr": 2400, "item": request.get("item", "cake")}


def make_client(facilitator, provider=stub_provider):
    app = FastAPI()
    app.include_router(create_x402_router(provider, seller_account={"crumbs": CAKESHOP}.get, facilitator=facilitator))
    return TestClient(app)


def paid_header(requirements=None, **overrides):
    accepted = requirements or payment_requirements("0.01", CAKESHOP, FEE_PAYER)
    payload = {"x402Version": 2, "accepted": accepted, "payload": {"transaction": "c2lnbmVk"}, **overrides}
    return {HEADER_SIGNATURE: encode_header(payload)}


def test_unpaid_request_gets_402_with_requirements():
    response = make_client(FakeFacilitator()).post("/x402/sellers/crumbs/quote", json={"item": "cake"})
    assert response.status_code == 402
    required = decode_header(response.headers[HEADER_REQUIRED])
    assert required["x402Version"] == 2
    [option] = required["accepts"]
    assert option == {"scheme": "exact", "network": "hedera:testnet", "amount": "10000", "asset": "0.0.429274",
                      "payTo": CAKESHOP, "maxTimeoutSeconds": 120, "extra": {"feePayer": FEE_PAYER}}
    assert required["resource"]["url"] == URL


def test_unknown_seller_is_404_before_payment():
    facilitator = FakeFacilitator()
    response = make_client(facilitator).post("/x402/sellers/sugar-rush/quote", json={}, headers=paid_header())
    assert response.status_code == 404 and facilitator.calls == []


def test_paid_request_verifies_runs_provider_then_settles():
    facilitator = FakeFacilitator()
    response = make_client(facilitator).post("/x402/sellers/crumbs/quote", json={"item": "cake"}, headers=paid_header())
    assert response.status_code == 200
    body = response.json()
    assert body["quote"] == {"seller_id": "crumbs", "price_inr": 2400, "item": "cake"}
    assert body["payment"]["transaction_id"] == f"{FEE_PAYER}@1796290000.000000001"
    assert body["payment"]["hashscan"].endswith(f"/transaction/{FEE_PAYER}-1796290000-000000001")
    assert decode_header(response.headers[HEADER_RESPONSE])["success"] is True
    assert [c[0] for c in facilitator.calls] == ["verify", "settle"]


@pytest.mark.parametrize("tamper", [{"amount": "1"}, {"payTo": "0.0.666"}, {"asset": "0.0.0"},
                                    {"network": "hedera:mainnet"}, {"extra": {"feePayer": "0.0.9"}}])
def test_mismatched_acceptance_is_rejected_without_facilitator(tamper):
    facilitator = FakeFacilitator()
    accepted = {**payment_requirements("0.01", CAKESHOP, FEE_PAYER), **tamper}
    response = make_client(facilitator).post("/x402/sellers/crumbs/quote", json={}, headers=paid_header(accepted))
    assert response.status_code == 402 and facilitator.calls == []


def test_malformed_header_is_400():
    response = make_client(FakeFacilitator()).post("/x402/sellers/crumbs/quote", json={},
                                                  headers={HEADER_SIGNATURE: "not base64!"})
    assert response.status_code == 400


def test_invalid_payment_is_402_and_never_settled():
    facilitator = FakeFacilitator(valid=False)
    response = make_client(facilitator).post("/x402/sellers/crumbs/quote", json={}, headers=paid_header())
    assert response.status_code == 402
    assert "signature_invalid" in decode_header(response.headers[HEADER_REQUIRED])["error"]
    assert [c[0] for c in facilitator.calls] == ["verify"]


def test_provider_failure_means_no_settlement():
    facilitator = FakeFacilitator()
    response = make_client(facilitator).post("/x402/sellers/crumbs/quote", json={"guests": -1}, headers=paid_header())
    assert response.status_code == 422
    assert [c[0] for c in facilitator.calls] == ["verify"]


def test_default_router_refuses_without_charging(monkeypatch):
    monkeypatch.setenv("HEDERA_CAKESHOP_ID", CAKESHOP)
    facilitator = FakeFacilitator()
    app = FastAPI()
    app.include_router(create_x402_router(facilitator=facilitator))
    response = TestClient(app).post("/x402/sellers/crumbs/quote", json={}, headers=paid_header())
    assert response.status_code == 503
    assert [c[0] for c in facilitator.calls] == ["verify"]


def test_settlement_failure_is_402_with_payment_response():
    response = make_client(FakeFacilitator(settle_ok=False)).post("/x402/sellers/crumbs/quote", json={},
                                                                  headers=paid_header())
    assert response.status_code == 402
    assert decode_header(response.headers[HEADER_RESPONSE])["errorReason"] == "insufficient_funds"


def test_facilitator_down_is_503_not_free():
    class Down(FakeFacilitator):
        def fee_payer(self, network="hedera:testnet"):
            raise ConnectionError("down")

    response = make_client(Down()).post("/x402/sellers/crumbs/quote", json={}, headers=paid_header())
    assert response.status_code == 503


def test_buyer_client_end_to_end_against_router():
    facilitator, payer = FakeFacilitator(), FakePayer()
    quote = pay_and_fetch_quote(URL, {"item": "cake"}, payer, http=make_client(facilitator))
    assert quote.quote["price_inr"] == 2400
    assert quote.transaction_id == f"{FEE_PAYER}@1796290000.000000001"
    assert quote.amount_units == 10_000 and payer.signed[0]["payTo"] == CAKESHOP
    verify_payload = facilitator.calls[0][1]
    assert verify_payload["payload"]["transaction"] == base64.b64encode(b"signed-transfer").decode()


def test_buyer_refuses_fee_above_cap():
    payer = FakePayer()
    with pytest.raises(X402Error) as err:
        pay_and_fetch_quote(URL, {}, payer, max_fee_usdc="0.001", http=make_client(FakeFacilitator()))
    assert err.value.reason == "fee_above_cap" and payer.signed == []


def test_select_requirement_skips_other_networks():
    evm = {"scheme": "exact", "network": "eip155:84532", "asset": "0x0", "amount": "1", "extra": {}}
    ours = payment_requirements("0.01", CAKESHOP, FEE_PAYER)
    assert select_requirement({"accepts": [evm, ours]}, 10_000) == ours
    with pytest.raises(X402Error):
        select_requirement({"accepts": [evm]}, 10_000)


def test_real_payer_builds_transfer_paid_by_facilitator():
    hiero = pytest.importorskip("hiero_sdk_python")
    from marketplace.onchain.escrow_config import HederaAccount
    from marketplace.x402.client import HederaX402Payer

    key = hiero.PrivateKey.generate_ecdsa()
    payer = HederaX402Payer(HederaAccount(PAYER, key.to_string_ecdsa_raw()))
    tx = hiero.Transaction.from_bytes(base64.b64decode(payer.sign_payment(payment_requirements("0.01", CAKESHOP, FEE_PAYER))))
    assert isinstance(tx, hiero.TransferTransaction)
    assert str(tx.transaction_id.account_id) == FEE_PAYER
    [(token, transfers)] = tx.token_transfers.items()
    assert str(token) == "0.0.429274"
    assert sorted((str(t.account_id), t.amount) for t in transfers) == [(CAKESHOP, 10_000), (PAYER, -10_000)]
    assert "<redacted>" in repr(payer)
    from hiero_sdk_python.hapi.sdk.transaction_list_pb2 import TransactionList
    from hiero_sdk_python.hapi.services.transaction_contents_pb2 import SignedTransaction

    from marketplace.x402.client import SECP256K1_N

    raw = TransactionList.FromString(base64.b64decode(payer.sign_payment(payment_requirements("0.01", CAKESHOP, FEE_PAYER))))
    for item in raw.transaction_list:  # every per-node body is signed, low-s, and verifies
        signed = SignedTransaction.FromString(item.signedTransactionBytes)
        [pair] = signed.sigMap.sigPair
        assert pair.pubKeyPrefix == key.public_key().to_bytes_raw()
        assert int.from_bytes(pair.ECDSA_secp256k1[32:], "big") <= SECP256K1_N // 2
        key.public_key().verify(pair.ECDSA_secp256k1, signed.bodyBytes)


def test_low_s_normalises_high_s():
    from marketplace.x402.client import SECP256K1_N, low_s

    high = (1).to_bytes(32, "big") + (SECP256K1_N - 5).to_bytes(32, "big")
    assert low_s(high) == (1).to_bytes(32, "big") + (5).to_bytes(32, "big")
    assert low_s(low_s(high)) == low_s(high)


def test_hashscan_link_format():
    assert hashscan_tx_url("0.0.1@2.3") == "https://hashscan.io/testnet/transaction/0.0.1-2-3"


def test_create_app_mounts_quote_route():
    from marketplace.api import create_app

    app = create_app(db=object(), service=object())
    assert "/x402/sellers/{seller_id}/quote" in app.openapi()["paths"]

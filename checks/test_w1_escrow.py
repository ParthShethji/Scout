"""W1 offline tests: escrow client helpers, allowance parsing, deployment record.

No network. Live checks are in test_w1_escrow_live.py (opt-in via SCOUT_LIVE_HEDERA=1).
"""
from __future__ import annotations

import json
import os
import re
import subprocess

import httpx
import pytest
from eth_abi import encode
from eth_utils import keccak

from marketplace.onchain import escrow_config as cfg
from marketplace.onchain.allowance import read_allowance
from marketplace.onchain.escrow_client import (
    PaymentInfo, build_payment_info, deal_salt, decode_error,
)

A = "0x" + "11" * 20
B = "0x" + "22" * 20
C = "0x" + "33" * 20


def test_deal_salt_is_deterministic_and_unique():
    assert deal_salt("deal-1") == deal_salt("deal-1")
    assert deal_salt("deal-1") != deal_salt("deal-2")
    assert 0 < deal_salt("deal-1") < 2**256
    with pytest.raises(ValueError):
        deal_salt("")


def test_build_payment_info_orders_expiries_and_uses_usdc():
    info = build_payment_info(operator=A, payer=B, receiver=C, max_amount=1_000_000, deal_id="d", now=1_000)
    assert info.preApprovalExpiry <= info.authorizationExpiry <= info.refundExpiry
    assert info.token == cfg.USDC_EVM_ADDRESS
    assert (info.minFeeBps, info.maxFeeBps) == (0, 0)
    assert info.salt == deal_salt("d")
    tup = info.as_tuple()
    assert len(tup) == 12 and tup[0] == "0x" + "11" * 20  # checksum of repeated digits is itself
    with pytest.raises(ValueError):
        build_payment_info(operator=A, payer=B, receiver=C, max_amount=0, deal_id="d")
    with pytest.raises(ValueError):
        build_payment_info(operator=A, payer=B, receiver=C, max_amount=1, deal_id="d",
                           pre_approval_ttl=100, authorization_ttl=10)


def test_payment_hash_encoding_matches_contract_layout():
    """Mirror of AuthCaptureEscrow.getHash: same deal -> same hash -> replay is rejected on-chain."""
    abi = json.loads((cfg.ABI_DIR / "AuthCaptureEscrow.json").read_text())
    names = [c["name"] for c in next(i for i in abi if i.get("name") == "getHash")["inputs"][0]["components"]]
    assert names == list(PaymentInfo.__dataclass_fields__)
    info = build_payment_info(operator=A, payer=B, receiver=C, max_amount=5, deal_id="x", now=0)
    types = ["address", "address", "address", "address", "uint120", "uint48", "uint48", "uint48",
             "uint16", "uint16", "address", "uint256"]
    h1 = keccak(encode(types, list(info.as_tuple())))
    h2 = keccak(encode(types, list(build_payment_info(operator=A, payer=B, receiver=C, max_amount=5,
                                                      deal_id="x", now=0).as_tuple())))
    assert h1 == h2


def test_usdc_units_and_long_zero_address():
    assert cfg.usdc_units("1") == 1_000_000
    assert cfg.usdc_units("0.000001") == 1
    with pytest.raises(ValueError):
        cfg.usdc_units("0.0000001")
    assert cfg.account_num_to_evm(cfg.USDC_TOKEN_ID) == cfg.USDC_EVM_ADDRESS


def test_keys_are_normalised_and_redacted():
    raw = "ab" * 32
    der = "3030020100300706052b8104000a04220420" + raw
    assert cfg._normalise_key(der) == "0x" + raw
    assert cfg._normalise_key("0x" + raw) == "0x" + raw
    with pytest.raises(cfg.ConfigError):
        cfg._normalise_key("abcd")
    acct = cfg.HederaAccount("0.0.1", "0x" + raw)
    assert raw not in repr(acct) and "redacted" in repr(acct)


def test_require_testnet_rejects_mainnet(monkeypatch):
    monkeypatch.setenv("HEDERA_NETWORK", "mainnet")
    with pytest.raises(cfg.ConfigError):
        cfg.require_testnet()
    monkeypatch.setenv("HEDERA_NETWORK", "testnet")
    monkeypatch.setenv("HEDERA_RPC_URL", "https://mainnet.hashio.io/api")
    with pytest.raises(cfg.ConfigError):
        cfg.require_testnet()


def test_read_allowance_parses_mirror_response():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/accounts/0.0.10/allowances/tokens")
        assert request.url.params["spender.id"] == "0.0.20"
        return httpx.Response(200, json={"allowances": [
            {"owner": "0.0.10", "spender": "0.0.20", "token_id": cfg.USDC_TOKEN_ID, "amount": 2500000,
             "amount_granted": 5000000}]})

    http = httpx.Client(transport=httpx.MockTransport(handler))
    assert read_allowance("0.0.10", "0.0.20", http=http, mirror_url="https://mirror.test/api/v1") == 2_500_000

    empty = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"allowances": []})))
    assert read_allowance("0.0.10", "0.0.20", http=empty, mirror_url="https://mirror.test/api/v1") == 0


def test_decode_error_maps_custom_errors():
    class Exc(Exception):
        data = "0x" + keccak(text="PaymentAlreadyCollected(bytes32)")[:4].hex() + "00" * 32

    assert decode_error(None, Exc()).startswith("PaymentAlreadyCollected")

    class Before(Exception):
        data = "0x" + keccak(text="BeforeAuthorizationExpiry(uint48,uint48)")[:4].hex()

    assert decode_error(None, Before()) == "BeforeAuthorizationExpiry"


def test_deployment_record_is_testnet_and_pins_upstream():
    record = cfg.load_deployment()
    assert record["chainId"] == 296 and record["network"] == "hedera-testnet"
    assert record["upstream"]["modified"] is False
    for name in ("AuthCaptureEscrow", "PreApprovalPaymentCollector"):
        c = record["contracts"][name]
        assert re.fullmatch(r"0x[0-9a-fA-F]{40}", c["evmAddress"])
        assert c["hashscan"].startswith("https://hashscan.io/testnet/")
    assert record["contracts"]["PreApprovalPaymentCollector"]["constructorArgs"] == [
        record["contracts"]["AuthCaptureEscrow"]["evmAddress"]]
    pinned = subprocess.run(["git", "-C", str(cfg.ROOT), "ls-tree", "HEAD", "contracts/commerce-payments"],
                            capture_output=True, text=True).stdout.split()
    index = subprocess.run(["git", "-C", str(cfg.ROOT), "ls-files", "-s", "contracts/commerce-payments"],
                           capture_output=True, text=True).stdout.split()
    gitlink = (pinned or index)
    if gitlink:
        assert record["upstream"]["commit"] in gitlink


def test_abis_expose_escrow_lifecycle():
    escrow = {i["name"] for i in cfg.load_abi("AuthCaptureEscrow") if i.get("type") == "function"}
    assert {"authorize", "capture", "void", "reclaim", "refund", "getHash", "getTokenStore"} <= escrow
    collector = {i["name"] for i in cfg.load_abi("PreApprovalPaymentCollector") if i.get("type") == "function"}
    assert "preApprove" in collector


def test_no_private_keys_in_tracked_w1_files():
    text = cfg.DEPLOYMENTS_FILE.read_text()
    for name, value in os.environ.items():
        if name.startswith("HEDERA_") and name.endswith("_KEY") and len(value) >= 64:
            assert value[-64:].lower() not in text.lower()
    assert not re.search(r"(?i)private.?key", text)

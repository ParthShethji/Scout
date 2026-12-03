"""W1 live checks against the deployed escrow on Hedera TESTNET. Opt-in only.

  SCOUT_LIVE_HEDERA=1 pytest checks/test_w1_escrow_live.py            # read-only
  SCOUT_LIVE_HEDERA=1 SCOUT_LIVE_HEDERA_WRITE=proxy|usdc pytest ...   # also spends testnet gas/tokens

Never runs in CI (skipped unless the flag is set).
"""
from __future__ import annotations

import os

import pytest

pytestmark = pytest.mark.skipif(os.environ.get("SCOUT_LIVE_HEDERA") != "1",
                                reason="live Hedera testnet checks are opt-in (SCOUT_LIVE_HEDERA=1)")


@pytest.fixture(scope="module")
def client():
    from marketplace.onchain.escrow_client import EscrowClient

    return EscrowClient()


def test_contracts_are_deployed(client):
    for contract in (client.escrow, client.collector):
        assert len(client.w3.eth.get_code(contract.address)) > 0
    assert client.w3.eth.chain_id == 296
    assert client.collector.functions.authCaptureEscrow().call() == client.escrow.address


def test_recorded_token_stores_match_contract(client):
    for operator, store in client.deployment.get("tokenStores", {}).items():
        assert client.token_store(operator) == store["tokenStore"]


def test_allowance_is_readable():
    from marketplace.onchain.allowance import read_allowance
    from marketplace.onchain.escrow_config import account_from_env

    buyer = account_from_env("HEDERA_BUYER_AGENT")
    assert read_allowance(buyer.account_id, "0.0.1") >= 0


@pytest.mark.skipif(os.environ.get("SCOUT_LIVE_HEDERA_WRITE") not in ("proxy", "usdc"),
                    reason="set SCOUT_LIVE_HEDERA_WRITE=proxy|usdc to run paid round-trips")
def test_day1_round_trips(client):
    from marketplace.onchain.escrow_checks import Day1Checks
    from marketplace.onchain.escrow_config import USDC_EVM_ADDRESS, USDC_TOKEN_ID, account_from_env

    token = os.environ["SCOUT_LIVE_HEDERA_WRITE"]
    if token == "usdc":
        token_id, token_evm, op_env = USDC_TOKEN_ID, USDC_EVM_ADDRESS, "HEDERA_ESCROW_OPERATOR"
    else:
        proxy = client.deployment["proxyTestToken"]
        token_id, token_evm, op_env = proxy["tokenId"], proxy["evmAddress"], "HEDERA_OPERATOR"
    operator, buyer, shop = (account_from_env(p) for p in (op_env, "HEDERA_BUYER_AGENT", "HEDERA_CAKESHOP"))
    amount = 100_000  # 0.1 token
    results = Day1Checks(client, operator, buyer, shop, token_id, token_evm, amount).run_all(4 * amount)
    assert all(results[k]["ok"] for k in ("capture", "void", "replay", "over_allowance", "reclaim"))

"""Day 4 live checks on Hedera TESTNET. Opt-in only.

  SCOUT_LIVE_HEDERA=1 pytest -s checks/test_d4_safety_live.py               # read-only registry checks
  SCOUT_LIVE_HEDERA=1 SCOUT_LIVE_HEDERA_WRITE=safety SCOUT_INR_PER_USDC=85 SCOUT_USDC_DEMO_SCALE=0.01 \
    pytest -s checks/test_d4_safety_live.py                                  # + dispute/void case (no net USDC)

The full evidence run (all cases, one 0.241176 USDC capture to our cake shop) is scripts/demo/safety_e2e.py.
"""
from __future__ import annotations

import os

import pytest

LIVE = os.environ.get("SCOUT_LIVE_HEDERA") == "1"
WRITE = LIVE and os.environ.get("SCOUT_LIVE_HEDERA_WRITE") == "safety"
pytestmark = pytest.mark.skipif(not LIVE, reason="live Hedera testnet check: set SCOUT_LIVE_HEDERA=1")


def test_live_reputation_registry_interface_and_read_back():
    from eth_utils import function_signature_to_4byte_selector as sel

    from marketplace.onchain.identity import verify_agent
    from marketplace.onchain.reputation import REPUTATION_ABI, ReputationClient, reputation_summary

    client = ReputationClient()
    w3 = client.w3
    assert w3.eth.chain_id == 296
    slot = "0x360894a13ba1a3210667c828492db98dca3e2076cc3735a920a3ca505d382bbc"  # ERC-1967 implementation
    impl = "0x" + w3.eth.get_storage_at(client.contract.address, slot).hex()[-40:]
    code = w3.eth.get_code(w3.to_checksum_address(impl)).hex()
    for item in REPUTATION_ABI:
        sig = f"{item['name']}({','.join(i['type'] for i in item['inputs'])})"
        assert sel(sig).hex() in code, sig
    summary = reputation_summary(206, client=client)
    check = verify_agent(206)
    assert check.reputation is not None and check.reputation.available
    assert check.reputation.count == summary["count"]


@pytest.mark.skipif(not WRITE, reason="moves testnet USDC into escrow and back: set SCOUT_LIVE_HEDERA_WRITE=safety")
def test_live_dispute_keeps_money_held_then_void():
    from marketplace.db import isolated_database
    from marketplace.onboarding import OnboardingService, seed_demo_user
    from marketplace.onchain.safety_cases import SafetyCases
    from marketplace.onchain.settlement_hedera import HederaEscrowSettlement
    from marketplace.seed import seed
    from marketplace.sellers.seed import seed_cake_shops

    settlement = HederaEscrowSettlement.from_env()
    with isolated_database() as db:
        seed(db); seed_cake_shops(db); seed_demo_user(OnboardingService(db))
        cases = SafetyCases(db, settlement, allowance=None)
        try:
            ev = cases.dispute()
        finally:
            cases.cleanup()
    assert ev["ok"], ev["checks"]

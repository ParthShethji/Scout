"""Day 4 on-chain safety cases on Hedera testnet (isolated database schema; real chain).

  set -a; . ./.env; set +a
  SCOUT_LIVE_HEDERA=1 SCOUT_SETTLEMENT=hedera SCOUT_INR_PER_USDC=85 SCOUT_USDC_DEMO_SCALE=0.01 \
    PYTHONPATH=.:agentic_commerce python scripts/demo/safety_e2e.py

  1. allowance top-up: buyer's HTS USDC allowance to the PreApprovalPaymentCollector = 4 USDC (no money moves)
  2. dispute: hold -> dispute -> capturableAmount still == amount, shop unpaid -> resolve(refund) = void
  3. timeout: hold with authorizationExpiry ~150 s ahead -> capture after expiry reverts -> payer reclaim
  5. release: hold -> capture 0.241176 USDC to our cake shop -> agent 205 gives ERC-8004 feedback to 206
  4. revoked allowance (run last so the allowance ends at exactly 4 USDC): allowance 0 mid-negotiation ->
     hold refused, mined authorize reverts (status 0), no money moves -> re-grant 4 USDC

Each ₹2,050 deal settles as 0.241176 testnet USDC (85 ₹/USDC x 0.01). Net USDC leaving our accounts: 0
(the one capture goes to our own cake shop account); HBAR gas only. Anything still held at the end is
voided/reclaimed. Writes deployments/day4-safety.json (tx hashes, HashScan links, balances).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from marketplace.db import isolated_database
from marketplace.onboarding import OnboardingService, seed_demo_user
from marketplace.onchain.allowance import read_allowance, set_allowance
from marketplace.onchain.escrow_config import (
    HASHSCAN, TESTNET_CHAIN_ID, USDC_DECIMALS, USDC_TOKEN_ID, require_testnet, usdc_units,
)
from marketplace.onchain.reputation import ReputationClient, give_feedback, reputation_summary, signer_from_env
from marketplace.onchain.safety_cases import SafetyCases
from marketplace.onchain.settlement_hedera import HederaEscrowSettlement
from marketplace.seed import seed
from marketplace.sellers.seed import seed_cake_shops

OUT = Path(__file__).resolve().parents[2] / "deployments" / "day4-safety.json"
REQUIRED = {"SCOUT_LIVE_HEDERA": "1", "SCOUT_SETTLEMENT": "hedera"}
ALLOWANCE_USDC = "4"


def tx_link(transaction_id: str | None) -> str | None:
    """HashScan link for an SDK transaction ID (0.0.N@S.NNN -> 0.0.N-S-NNN)."""
    if not transaction_id:
        return None
    account, _, valid = transaction_id.partition("@")
    return f"{HASHSCAN}/transaction/{account}-{valid.replace('.', '-')}" if valid else \
        f"{HASHSCAN}/transaction/{transaction_id}"


class LiveAllowance:
    """Buyer -> PreApprovalPaymentCollector HTS allowance (granted by the buyer key, read via mirror)."""

    def __init__(self, owner, spender_id: str, sleep=time.sleep):
        self.owner, self.spender, self.sleep = owner, spender_id, sleep

    def read(self) -> int:
        return read_allowance(self.owner.account_id, self.spender, USDC_TOKEN_ID)

    def set(self, units: int) -> dict:
        res = set_allowance(self.owner, self.spender, units, USDC_TOKEN_ID)
        out = {"function": "approveTokenAllowance", "amount_units": units, "status": res.status,
               "transaction_id": res.transaction_id, "hashscan": tx_link(res.transaction_id)}
        print(f"  allowance -> {units / 10**USDC_DECIMALS:g} USDC: {out['hashscan']}")
        return out

    def wait_for(self, units: int, timeout_s: int = 60) -> int:
        deadline = time.monotonic() + timeout_s
        while True:
            value = self.read()
            if value == units or time.monotonic() > deadline:
                return value
            self.sleep(3)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--only", default="1,2,3,5,4", help="comma-separated cases, run in this order")
    args = parser.parse_args(argv)
    missing = [k for k, v in REQUIRED.items() if os.environ.get(k) != v] + \
              [k for k in ("SCOUT_INR_PER_USDC", "SCOUT_USDC_DEMO_SCALE") if not os.environ.get(k)]
    if missing:
        sys.exit(f"set {', '.join(missing)} (see docstring)")
    require_testnet()
    settlement = HederaEscrowSettlement.from_env()
    if settlement.client.w3.eth.chain_id != TESTNET_CHAIN_ID:
        sys.exit("RPC is not Hedera testnet (chain 296); refusing")
    collector = settlement.client.deployment["contracts"]["PreApprovalPaymentCollector"]["contractId"]
    allowance = LiveAllowance(settlement.payer, collector)
    rep_client = ReputationClient()
    signer = signer_from_env()
    feedback = lambda deal, score, **kw: give_feedback(deal, score, client=rep_client, signer=signer, **kw)  # noqa: E731
    summary_fn = lambda agent_id: reputation_summary(agent_id, client=rep_client)  # noqa: E731

    summary: dict = {"ranAt": datetime.now(timezone.utc).isoformat(timespec="seconds"), "network": "hedera-testnet",
                     "chainId": TESTNET_CHAIN_ID, "token": USDC_TOKEN_ID,
                     "escrow": settlement.client.escrow.address, "collector": collector,
                     "accounts": {"buyer": settlement.payer.account_id, "operator": settlement.operator.account_id,
                                  "shop_evm": settlement.receiver,
                                  "escrow_store": settlement.client.token_store(settlement.operator.evm_address)},
                     "conversion": settlement.conversion.convert(205000), "cases": {}}
    ok = True
    with isolated_database() as db:
        seed(db); seed_cake_shops(db)
        seed_demo_user(OnboardingService(db))
        cases = SafetyCases(db, settlement, allowance=allowance, give_feedback=feedback,
                            reputation_summary=summary_fn)
        summary["balances_start"] = cases.balances()
        summary["allowance_start_units"] = allowance.read()
        runners = {"1": lambda: cases.allowance_topup(usdc_units(ALLOWANCE_USDC)), "2": cases.dispute,
                   "3": cases.timeout, "4": lambda: cases.revoked_allowance(usdc_units(ALLOWANCE_USDC)),
                   "5": cases.release_and_feedback}
        try:
            for case in [c.strip() for c in args.only.split(",") if c.strip()]:
                try:
                    result = runners[case]()
                except Exception as exc:  # record and keep going; cleanup below
                    result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
                    cases.evidence.setdefault(f"{case}_failed", result)
                ok &= bool(result.get("ok"))
                print(f"case {case}: {'PASS' if result.get('ok') else 'FAIL'}"
                      + ("" if result.get("ok") else f" {result.get('checks') or result.get('error')}"))
        finally:
            summary["cleanup_txs"] = [{"txHash": h, "hashscan": f"{HASHSCAN}/transaction/{h}"}
                                      for h in cases.cleanup()]
            summary["cases"] = cases.evidence
            summary["balances_end"] = cases.balances()
            if "4" in args.only and allowance.read() != usdc_units(ALLOWANCE_USDC):  # never leave it revoked
                summary["allowance_restore_tx"] = allowance.set(usdc_units(ALLOWANCE_USDC))
                allowance.wait_for(usdc_units(ALLOWANCE_USDC))
            summary["allowance_end_units"] = allowance.read()
    start, end = summary["balances_start"], summary["balances_end"]
    summary["net_change_units"] = {k: end[k] - start[k] for k in start}
    summary["ok"] = ok
    OUT.write_text(json.dumps(summary, indent=2, default=str) + "\n")
    print("PASSED" if ok else "FAILED", f"-> {OUT}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

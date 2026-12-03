"""Run the live Day-1 escrow checks on Hedera testnet and record the evidence.

  PYTHONPATH=.:agentic_commerce python scripts/hedera/escrow_roundtrip.py --token usdc  [--amount 1] [--fund 5]
  PYTHONPATH=.:agentic_commerce python scripts/hedera/escrow_roundtrip.py --token proxy   # SCOUTTD stand-in

--fund N moves N tokens operator -> buyer agent first (native HTS transfer).
Results go to deployments/hedera-testnet.json under day1Checks.<token>.
"""
from __future__ import annotations

import argparse
import json
from datetime import datetime, timezone

from marketplace.onchain.allowance import token_balance, transfer_token
from marketplace.onchain.escrow_checks import Day1Checks
from marketplace.onchain.escrow_client import EscrowClient
from marketplace.onchain.escrow_config import (
    DEPLOYMENTS_FILE, USDC_EVM_ADDRESS, USDC_TOKEN_ID, account_from_env, load_deployment, usdc_units,
)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--token", choices=["usdc", "proxy"], default="usdc")
    parser.add_argument("--amount", default="1", help="per-payment amount (decimal)")
    parser.add_argument("--fund", default="0", help="tokens to move funding operator -> buyer first")
    parser.add_argument("--operator-env", help="escrow operator env prefix "
                        "(default: HEDERA_ESCROW_OPERATOR for usdc, HEDERA_OPERATOR for proxy)")
    args = parser.parse_args()
    deployment = load_deployment()
    if args.token == "usdc":
        token_id, token_evm = USDC_TOKEN_ID, USDC_EVM_ADDRESS
    else:
        token_id, token_evm = deployment["proxyTestToken"]["tokenId"], deployment["proxyTestToken"]["evmAddress"]
    op_env = args.operator_env or ("HEDERA_ESCROW_OPERATOR" if args.token == "usdc" else "HEDERA_OPERATOR")
    if args.token != "usdc" and op_env == "HEDERA_ESCROW_OPERATOR":
        raise SystemExit("Refusing: the USDC escrow operator's TokenStore must only ever see USDC")
    funder = account_from_env("HEDERA_OPERATOR")
    operator, buyer, shop = (account_from_env(p) for p in (op_env, "HEDERA_BUYER_AGENT", "HEDERA_CAKESHOP"))
    store = EscrowClient(deployment).token_store(operator.evm_address)
    if operator.evm_address not in deployment.get("tokenStores", {}):
        raise SystemExit(f"TokenStore {store} for {op_env} not materialised; run prepare_token_store.py first")
    amount = usdc_units(args.amount)
    if usdc_units(args.fund):
        print(f"fund buyer: {transfer_token(funder, buyer.account_id, usdc_units(args.fund), token_id)}")
    print(f"buyer {buyer.account_id} balance (mirror): {token_balance(buyer.account_id, token_id)}")

    checks = Day1Checks(EscrowClient(deployment), operator, buyer, shop, token_id, token_evm, amount)
    try:
        results = checks.run_all(allowance_total=4 * amount)
        ok = True
    except Exception as exc:  # record partial evidence, then fail loudly
        results, ok = dict(checks.results, error=f"{type(exc).__name__}: {exc}"), False
        print(f"FAILED: {results['error']}")
    record = json.loads(DEPLOYMENTS_FILE.read_text())
    record.setdefault("day1Checks", {})[args.token] = {
        "ranAt": datetime.now(timezone.utc).isoformat(timespec="seconds"), "tokenId": token_id,
        "amountUnits": amount, "runId": checks.run_id, "passed": ok, "results": results,
        "operator": {"env": op_env, "accountId": operator.account_id}, "tokenStore": store,
    }
    DEPLOYMENTS_FILE.write_text(json.dumps(record, indent=2, default=str) + "\n")
    print("PASSED" if ok else "see deployments/hedera-testnet.json for partial results")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

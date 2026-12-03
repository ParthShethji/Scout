"""Grant / read / revoke the buyer agent's native HTS (HIP-336) USDC allowance.

The default spender is the deployed PreApprovalPaymentCollector, the contract
that pulls funds into escrow via the HTS ERC-20 facade ``transferFrom``.

  python scripts/hedera/allowance.py associate               # once, before the first grant
  python scripts/hedera/allowance.py read
  python scripts/hedera/allowance.py grant --amount 5        # 5 USDC
  python scripts/hedera/allowance.py revoke
  (run from repo root with PYTHONPATH=.:agentic_commerce)
"""
from __future__ import annotations

import argparse

from marketplace.onchain.allowance import associate_token, read_allowance, revoke_allowance, set_allowance
from marketplace.onchain.escrow_config import (
    HASHSCAN, USDC_DECIMALS, USDC_TOKEN_ID, account_from_env, load_deployment, usdc_units,
)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="HTS USDC allowance (testnet)")
    parser.add_argument("action", choices=["associate", "grant", "read", "revoke"])
    parser.add_argument("--amount", help="decimal token amount for grant, e.g. 5 or 1.25")
    parser.add_argument("--owner-env", default="HEDERA_BUYER_AGENT", help="env prefix of the owner account")
    parser.add_argument("--spender", help="spender 0.0.N (default: deployed PreApprovalPaymentCollector)")
    parser.add_argument("--token", default=USDC_TOKEN_ID)
    args = parser.parse_args(argv)

    owner = account_from_env(args.owner_env)
    spender = args.spender or load_deployment()["contracts"]["PreApprovalPaymentCollector"]["contractId"]
    if args.action == "associate":
        print(f"associate {owner.account_id} with {args.token}: {associate_token(owner, args.token)}")
        return 0
    if args.action == "grant":
        if not args.amount:
            parser.error("grant requires --amount")
        result = set_allowance(owner, spender, usdc_units(args.amount), args.token)
    elif args.action == "revoke":
        result = revoke_allowance(owner, spender, args.token)
    else:
        units = read_allowance(owner.account_id, spender, args.token)
        print(f"allowance {owner.account_id} -> {spender} token {args.token}: "
              f"{units} units ({units / 10**USDC_DECIMALS:g})")
        return 0
    print(f"{args.action}: {result.owner} -> {result.spender} token {result.token_id} = {result.amount} units "
          f"[{result.status}] tx {result.transaction_id} {HASHSCAN}/transaction/{result.transaction_id}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

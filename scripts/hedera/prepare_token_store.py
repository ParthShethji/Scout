"""Materialise the operator's TokenStore address as a Hedera account (no source change).

Why: AuthCaptureEscrow escrows funds in a per-operator TokenStore at a
CREATE2-predicted address that is only deployed on the first payout. Before
the first authorize, the escrow calls ``IERC20(token).balanceOf(tokenStore)``;
the HTS ERC-20 facade reverts with INVALID_ACCOUNT_ID for an address that is
not yet a Hedera account. Sending a little HBAR to that EVM address lazy-creates
a hollow account (unlimited auto token associations), so balanceOf returns 0,
transferFrom into it auto-associates the token, and the escrow's later CREATE2
deploys the TokenStore code onto that same address.

IMPORTANT: once CREATE2 converts the hollow account into the TokenStore contract
it has max_automatic_token_associations=0, so it keeps only the tokens it saw
while hollow. Use one operator per token and make its first authorize USDC.

Usage: PYTHONPATH=.:agentic_commerce python scripts/hedera/prepare_token_store.py \
         [--operator-env HEDERA_ESCROW_OPERATOR] [--hbar 1]
"""
from __future__ import annotations

import argparse
import json
import time

import httpx

from marketplace.onchain.allowance import MAX_FEE_HBAR, _close, _status_name, testnet_client
from marketplace.onchain.escrow_client import EscrowClient
from marketplace.onchain.escrow_config import DEPLOYMENTS_FILE, HASHSCAN, TESTNET_MIRROR_URL, account_from_env


def mirror_account(evm: str) -> dict | None:
    r = httpx.get(f"{TESTNET_MIRROR_URL}/accounts/{evm}", timeout=20)
    return r.json() if r.status_code == 200 else None


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--hbar", type=float, default=1.0)
    parser.add_argument("--operator-env", default="HEDERA_ESCROW_OPERATOR")
    args = parser.parse_args()
    from hiero_sdk_python import AccountId, Hbar, TransferTransaction

    operator = account_from_env(args.operator_env)
    funder = account_from_env("HEDERA_OPERATOR")
    store = EscrowClient().token_store(operator.evm_address)
    existing = mirror_account(store)
    if existing:
        tokens = [t["token_id"] for t in existing.get("balance", {}).get("tokens", [])]
        print(f"token store {store} already exists as {existing['account']} "
              f"(maxAutoAssoc={existing['max_automatic_token_associations']}, associated={tokens})")
        return 0
    tinybars = int(args.hbar * 100_000_000)
    client = testnet_client(funder)
    try:
        tx = (TransferTransaction()
              .add_hbar_transfer(AccountId.from_string(funder.account_id), -tinybars)
              .add_hbar_transfer(AccountId.from_evm_address(store, 0, 0), tinybars))
        tx.transaction_fee = Hbar(MAX_FEE_HBAR)
        receipt = tx.execute(client)
        status = _status_name(receipt.status)
    finally:
        _close(client)
    if status != "SUCCESS":
        raise RuntimeError(f"lazy-create transfer failed: {status}")
    for _ in range(20):
        acct = mirror_account(store)
        if acct:
            break
        time.sleep(3)
    else:
        raise RuntimeError("mirror node has no account for the token store yet")
    print(f"token store {store} -> {acct['account']} maxAutoAssoc={acct['max_automatic_token_associations']} "
          f"tx {receipt.transaction_id} {HASHSCAN}/account/{acct['account']}")
    record = json.loads(DEPLOYMENTS_FILE.read_text())
    record.setdefault("tokenStores", {})[operator.evm_address] = {
        "operatorAccountId": operator.account_id, "tokenStore": store, "accountId": acct["account"],
        "materialisedBy": str(receipt.transaction_id),
        "note": "hollow account via HBAR lazy-create; first authorize must be USDC",
    }
    DEPLOYMENTS_FILE.write_text(json.dumps(record, indent=2, default=str) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

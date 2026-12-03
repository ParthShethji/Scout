"""Create a 6-decimal HTS *test* token (operator treasury) as a USDC stand-in.

Used only to exercise the escrow's HTS mechanics while faucet USDC is pending.
The token ID is recorded under ``proxyTestToken`` in deployments/hedera-testnet.json.
Usage: PYTHONPATH=.:agentic_commerce python scripts/hedera/create_test_token.py
"""
from __future__ import annotations

import json

from marketplace.onchain.allowance import _close, _status_name, testnet_client
from marketplace.onchain.escrow_config import DEPLOYMENTS_FILE, HASHSCAN, account_from_env, account_num_to_evm


def main() -> int:
    from hiero_sdk_python import AccountId, Hbar, SupplyType, TokenCreateTransaction, TokenType
    from hiero_sdk_python.tokens.token_create_transaction import TokenParams

    record = json.loads(DEPLOYMENTS_FILE.read_text())
    if record.get("proxyTestToken"):
        print(f"proxy test token already exists: {record['proxyTestToken']['tokenId']}")
        return 0
    operator = account_from_env("HEDERA_OPERATOR")
    client = testnet_client(operator)
    try:
        params = TokenParams(token_name="Scout Escrow Test Dollar", token_symbol="SCOUTTD",
                             treasury_account_id=AccountId.from_string(operator.account_id), decimals=6,
                             initial_supply=1_000 * 10**6, token_type=TokenType.FUNGIBLE_COMMON,
                             supply_type=SupplyType.INFINITE)
        tx = TokenCreateTransaction(params)
        tx.transaction_fee = Hbar(50)
        receipt = tx.execute(client)
    finally:
        _close(client)
    if _status_name(receipt.status) != "SUCCESS":
        raise RuntimeError(f"TokenCreate failed: {_status_name(receipt.status)}")
    token_id = str(receipt.token_id)
    record["proxyTestToken"] = {
        "tokenId": token_id, "evmAddress": account_num_to_evm(token_id), "symbol": "SCOUTTD", "decimals": 6,
        "keys": "none (no admin/freeze/kyc/wipe/pause/supply key)", "purpose": "USDC stand-in for Day-1 HTS checks",
        "hashscan": f"{HASHSCAN}/token/{token_id}",
    }
    DEPLOYMENTS_FILE.write_text(json.dumps(record, indent=2) + "\n")
    print(f"Created {token_id} {HASHSCAN}/token/{token_id}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Create the buyer-agent (payer), cake-shop (receiver) and escrow-operator testnet accounts.

ECDSA keys with an EVM alias (so they can sign EVM transactions) and unlimited
automatic token associations. IDs and keys are appended to ``.env`` ONLY; the
script never prints a key. Refuses to overwrite existing entries.

Usage: PYTHONPATH=.:agentic_commerce python scripts/hedera/create_accounts.py
"""
from __future__ import annotations

import argparse
import os

from marketplace.onchain.allowance import _status_name, testnet_client
from marketplace.onchain.escrow_config import HASHSCAN, ROOT, account_from_env, load_dotenv_if_present

ACCOUNTS = {"HEDERA_BUYER_AGENT": "Scout buyer agent (payer)", "HEDERA_CAKESHOP": "Scout demo cake shop (receiver)",
            # Dedicated escrow operator: its TokenStore must see USDC first (see deployments findings).
            "HEDERA_ESCROW_OPERATOR": "Scout escrow operator (USDC only)"}
HBAR_DEFAULTS = {"HEDERA_BUYER_AGENT": 20, "HEDERA_CAKESHOP": 5, "HEDERA_ESCROW_OPERATOR": 40}


def create(client, memo: str, hbar: int) -> tuple[str, str]:
    from hiero_sdk_python import AccountCreateTransaction, Hbar, PrivateKey

    key = PrivateKey.generate_ecdsa()
    tx = (AccountCreateTransaction().set_key_with_alias(key).set_initial_balance(Hbar(hbar))
          .set_max_automatic_token_associations(-1).set_account_memo(memo))
    receipt = tx.execute(client)
    if _status_name(receipt.status) != "SUCCESS":
        raise RuntimeError(f"AccountCreate failed: {_status_name(receipt.status)}")
    return str(receipt.account_id), key.to_string_ecdsa_raw()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.parse_args()
    load_dotenv_if_present()
    env_path = ROOT / ".env"
    client = testnet_client(account_from_env("HEDERA_OPERATOR"))
    lines = []
    for prefix, memo in ACCOUNTS.items():
        if os.environ.get(f"{prefix}_ID"):
            print(f"{prefix}_ID already set ({os.environ[f'{prefix}_ID']}); skipping")
            continue
        hbar = HBAR_DEFAULTS[prefix]
        account_id, key_hex = create(client, memo, hbar)
        lines += [f"{prefix}_ID={account_id}", f"{prefix}_KEY={key_hex}"]
        print(f"Created {prefix}: {account_id} {HASHSCAN}/account/{account_id}")
    if lines:
        with open(env_path, "a") as fh:  # .env is gitignored; keys live only here
            fh.write("\n# --- W1 testnet accounts (created by scripts/hedera/create_accounts.py) ---\n")
            fh.write("\n".join(lines) + "\n")
        print(f"Appended {len(lines) // 2} account(s) to .env (keys not shown)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

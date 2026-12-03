"""Create and fund the dedicated x402 test payer (Hedera TESTNET only).

1. Operator creates an ECDSA account (EVM alias, no automatic token associations,
   ``--hbar`` initial HBAR). ID/key are appended to ``.env`` as
   ``HEDERA_X402_PAYER_ID`` / ``HEDERA_X402_PAYER_KEY``; the key is never printed.
2. The payer explicitly associates with Circle USDC (0.0.429274).
3. With ``--fund``: the buyer agent sends exactly 1 USDC (one native HTS
   transfer), only if the payer currently holds no USDC.

Usage: PYTHONPATH=.:agentic_commerce python scripts/hedera/x402_setup_payer.py [--fund]
"""
from __future__ import annotations

import argparse
import os

import httpx

from marketplace.onchain.allowance import _status_name, associate_token, testnet_client, token_balance, transfer_token
from marketplace.onchain.escrow_config import (HASHSCAN, ROOT, TESTNET_MIRROR_URL, USDC_TOKEN_ID, account_from_env, load_dotenv_if_present,
                                                require_testnet, usdc_units)

PREFIX = "HEDERA_X402_PAYER"
FUND_USDC = "1"


def create_payer(hbar: int) -> str:
    from hiero_sdk_python import AccountCreateTransaction, Hbar, PrivateKey

    client = testnet_client(account_from_env("HEDERA_OPERATOR"))
    key = PrivateKey.generate_ecdsa()
    tx = (AccountCreateTransaction().set_key_with_alias(key).set_initial_balance(Hbar(hbar))
          .set_max_automatic_token_associations(0).set_account_memo("Scout x402 quote-fee test payer"))
    receipt = tx.execute(client)
    if _status_name(receipt.status) != "SUCCESS":
        raise RuntimeError(f"AccountCreate failed: {_status_name(receipt.status)}")
    account_id = str(receipt.account_id)
    with open(ROOT / ".env", "a") as fh:  # gitignored; the key lives only here
        fh.write(f"\n# --- W2 x402 test payer (scripts/hedera/x402_setup_payer.py) ---\n"
                 f"{PREFIX}_ID={account_id}\n{PREFIX}_KEY={key.to_string_ecdsa_raw()}\n")
    os.environ[f"{PREFIX}_ID"], os.environ[f"{PREFIX}_KEY"] = account_id, key.to_string_ecdsa_raw()
    print(f"Created {PREFIX}: {account_id} {HASHSCAN}/account/{account_id} (key appended to .env, not shown)")
    return account_id


def is_associated(account_id: str) -> bool:
    response = httpx.get(f"{TESTNET_MIRROR_URL}/accounts/{account_id}/tokens", params={"token.id": USDC_TOKEN_ID},
                         timeout=20)
    return response.status_code == 200 and bool(response.json().get("tokens"))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--hbar", type=int, default=5, help="initial HBAR from the operator (default 5)")
    parser.add_argument("--fund", action="store_true", help=f"send exactly {FUND_USDC} USDC from the buyer agent")
    args = parser.parse_args()
    load_dotenv_if_present()
    require_testnet()
    account_id = os.environ.get(f"{PREFIX}_ID", "").strip() or create_payer(args.hbar)
    payer = account_from_env(PREFIX)
    if is_associated(account_id):  # skip a paid no-op (TOKEN_ALREADY_ASSOCIATED still costs ~1 HBAR)
        print("USDC association: already associated")
    else:
        print("USDC association:", associate_token(payer, USDC_TOKEN_ID))
    balance = token_balance(account_id)
    if args.fund:
        if balance > 0:
            print(f"Payer already holds {balance} USDC units; not funding again")
        else:
            tx_id = transfer_token(account_from_env("HEDERA_BUYER_AGENT"), account_id, usdc_units(FUND_USDC))
            print(f"Funded {FUND_USDC} USDC from buyer agent: tx {tx_id}")
    print(f"Payer {account_id} USDC units (mirror, may lag a few seconds): {token_balance(account_id)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

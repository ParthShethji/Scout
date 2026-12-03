"""Deploy the official, unmodified Commerce Payments contracts to Hedera TESTNET.

Deploys AuthCaptureEscrow and PreApprovalPaymentCollector(escrow) from the
upstream Foundry build (``FOUNDRY_PROFILE=deploy forge build`` inside
contracts/commerce-payments, pinned submodule). Upstream's Deploy.s.sol
deploys the ERC3009 collector, which cannot work with HTS USDC (no ERC-3009),
so we deploy the upstream PreApprovalPaymentCollector artifact instead.

Usage (from repo root):
  PYTHONPATH=.:agentic_commerce python scripts/hedera/deploy_escrow.py [--force]
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from datetime import datetime, timezone

import httpx
from eth_account import Account
from eth_utils import keccak
from web3 import Web3

from marketplace.onchain.escrow_config import (
    DEPLOYMENTS_FILE, HASHSCAN, ROOT, TESTNET_CHAIN_ID, TESTNET_MIRROR_URL, TESTNET_RPC_URL,
    USDC_EVM_ADDRESS, USDC_TOKEN_ID, account_from_env, require_testnet,
)

UPSTREAM = ROOT / "contracts" / "commerce-payments"
ARTIFACT = str(UPSTREAM / "out" / "{0}.sol" / "{0}.json")


def artifact(name: str) -> dict:
    data = json.loads(open(ARTIFACT.format(name)).read())
    return {"abi": data["abi"], "bytecode": data["bytecode"]["object"],
            "compiler": data["metadata"]["compiler"]["version"],
            "settings": {k: data["metadata"]["settings"].get(k) for k in ("optimizer", "viaIR", "evmVersion")}}


def mirror_contract(evm: str, attempts: int = 20) -> dict:
    for _ in range(attempts):
        r = httpx.get(f"{TESTNET_MIRROR_URL}/contracts/{evm}", timeout=20)
        if r.status_code == 200:
            return r.json()
        time.sleep(3)
    raise RuntimeError(f"Mirror node has no record of {evm}")


def deploy(w3: Web3, signer, name: str, args: tuple = (), gas: int | None = None) -> dict:
    art = artifact(name)
    factory = w3.eth.contract(abi=art["abi"], bytecode=art["bytecode"])
    ctor = factory.constructor(*args)
    estimate = gas or int(ctor.estimate_gas({"from": signer.address}) * 1.25)
    tx = ctor.build_transaction({"from": signer.address, "chainId": TESTNET_CHAIN_ID, "gas": estimate,
                                 "gasPrice": w3.eth.gas_price,
                                 "nonce": w3.eth.get_transaction_count(signer.address)})
    tx_hash = w3.eth.send_raw_transaction(signer.sign_transaction(tx).raw_transaction)
    receipt = w3.eth.wait_for_transaction_receipt(tx_hash, timeout=180)
    if receipt.status != 1 or not receipt.contractAddress:
        raise RuntimeError(f"{name} deployment failed: 0x{tx_hash.hex()}")
    evm = Web3.to_checksum_address(receipt.contractAddress)
    info = mirror_contract(evm)
    print(f"{name}: {evm} ({info['contract_id']}) tx 0x{tx_hash.hex().removeprefix('0x')}")
    return {
        "evmAddress": evm, "contractId": info["contract_id"],
        "txHash": "0x" + tx_hash.hex().removeprefix("0x"), "gasUsed": receipt.gasUsed,
        "constructorArgs": [str(a) for a in args],
        "maxAutomaticTokenAssociations": info.get("max_automatic_token_associations"),
        "runtimeBytecodeKeccak": "0x" + keccak(w3.eth.get_code(evm)).hex(),
        "compiler": art["compiler"], "compilerSettings": art["settings"],
        "hashscan": f"{HASHSCAN}/contract/{evm}",
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--force", action="store_true", help="redeploy even if a record exists")
    args = parser.parse_args()
    require_testnet()
    if DEPLOYMENTS_FILE.exists() and not args.force:
        print(f"{DEPLOYMENTS_FILE} exists; pass --force to redeploy", file=sys.stderr)
        return 1
    operator = account_from_env("HEDERA_OPERATOR")
    w3 = Web3(Web3.HTTPProvider(TESTNET_RPC_URL, request_kwargs={"timeout": 120}))
    if w3.eth.chain_id != TESTNET_CHAIN_ID:
        raise SystemExit(f"Refusing: RPC chain id {w3.eth.chain_id} != {TESTNET_CHAIN_ID}")
    signer = Account.from_key(operator.private_key_hex)
    sha = subprocess.check_output(["git", "-C", str(UPSTREAM), "rev-parse", "HEAD"], text=True).strip()

    escrow = deploy(w3, signer, "AuthCaptureEscrow")
    collector = deploy(w3, signer, "PreApprovalPaymentCollector", (escrow["evmAddress"],))
    escrow_c = w3.eth.contract(address=escrow["evmAddress"], abi=artifact("AuthCaptureEscrow")["abi"])
    impl = escrow_c.functions.tokenStoreImplementation().call()
    store = escrow_c.functions.getTokenStore(signer.address).call()

    record = {
        "network": "hedera-testnet", "chainId": TESTNET_CHAIN_ID,
        "deployedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "deployer": {"accountId": operator.account_id, "evmAddress": signer.address},
        "upstream": {"repo": "https://github.com/base/commerce-payments", "tag": "v1.1.0", "commit": sha,
                     "path": "contracts/commerce-payments", "modified": False,
                     "buildProfile": "deploy (via_ir, optimizer_runs=100000, evm cancun)"},
        "contracts": {"AuthCaptureEscrow": escrow, "PreApprovalPaymentCollector": collector},
        "tokenStore": {"implementation": impl, "operatorTokenStore": store, "operator": signer.address,
                       "note": "CREATE2 clone deployed lazily by the escrow on first send; holds escrowed funds"},
        "token": {"symbol": "USDC", "tokenId": USDC_TOKEN_ID, "evmAddress": USDC_EVM_ADDRESS, "decimals": 6},
    }
    DEPLOYMENTS_FILE.parent.mkdir(parents=True, exist_ok=True)
    DEPLOYMENTS_FILE.write_text(json.dumps(record, indent=2) + "\n")
    print(f"Recorded {DEPLOYMENTS_FILE}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

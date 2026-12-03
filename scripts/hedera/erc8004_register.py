"""Register Scout's demo agents on the shared ERC-8004 Identity Registry (Hedera testnet).

Usage (from the repo root):
    PYTHONPATH=. python scripts/hedera/erc8004_register.py [--dry-run] [--only scout-buyer|crumbs]

Idempotent: agents already recorded in deployments/erc8004-agents.json and still
owned by their owner key are not re-registered; only their agentURI is synced
(setAgentURI) when the rendered registration file changed (e.g. a new
SCOUT_PUBLIC_BASE_URL or HEDERA_CAKESHOP_EVM_ADDRESS).

Why on-chain ``data:`` URIs: the backend is a local prototype with no public
host, so an https agentURI would be unreachable for judges and would ask
verifiers to trust our own server. A base64 data: URI (explicitly allowed by
ERC-8004) makes the registration fully on chain, readable from HashScan, and
verifiable with nothing but a Hedera RPC. Updates cost one setAgentURI tx.

Each agent has its own owner key (ERC8004_*_OWNER_KEY, generated on first run and
appended to .env, never printed), so the backend operator, which will later post
reputation feedback, never owns the agents it rates (the registry forbids
self-feedback). The operator only funds those owner accounts with a little HBAR.
Sugar Rush Bakery is intentionally never registered.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

from dotenv import dotenv_values
from eth_account import Account
from web3 import Web3

from marketplace.onchain.identity_registration import (
    DEPLOYMENTS_FILE,
    HEDERA_TESTNET_CHAIN_ID,
    HEDERA_TESTNET_RPC_URL,
    IDENTITY_REGISTRY,
    REGISTERED_AGENTS,
    REPUTATION_REGISTRY,
    UNREGISTERED_FIXTURE,
    REPO_ROOT,
    agent_registry_id,
    hashscan_url,
    load_template,
    render_registration,
    sha256_hex,
    to_data_uri,
)

ENV_FILE = REPO_ROOT / ".env"
OWNER_KEY_ENV = {"scout-buyer": "ERC8004_BUYER_OWNER_KEY", "crumbs": "ERC8004_CAKESHOP_OWNER_KEY"}
PAYOUT_ENV = {"scout-buyer": "HEDERA_BUYER_AGENT_EVM_ADDRESS", "crumbs": "HEDERA_CAKESHOP_EVM_ADDRESS"}
MIN_OWNER_HBAR, FUND_OWNER_HBAR = 3, 10
LAZY_CREATE_GAS = 800_000
IDENTITY_ABI = [
    {"name": "register", "type": "function", "stateMutability": "nonpayable", "inputs": [], "outputs": [{"name": "agentId", "type": "uint256"}]},
    {"name": "setAgentURI", "type": "function", "stateMutability": "nonpayable",
     "inputs": [{"name": "agentId", "type": "uint256"}, {"name": "newURI", "type": "string"}], "outputs": []},
    {"name": "ownerOf", "type": "function", "stateMutability": "view", "inputs": [{"name": "tokenId", "type": "uint256"}], "outputs": [{"name": "", "type": "address"}]},
    {"name": "tokenURI", "type": "function", "stateMutability": "view", "inputs": [{"name": "tokenId", "type": "uint256"}], "outputs": [{"name": "", "type": "string"}]},
]
REGISTERED_TOPIC = Web3.keccak(text="Registered(uint256,string,address)")


def _key_bytes(raw: str) -> bytes:
    value = raw.strip().removeprefix("0x")
    return bytes.fromhex(value[-64:])  # tolerate DER-prefixed ECDSA exports


def _ensure_owner_key(env: dict[str, str], name: str, dry_run: bool) -> Account | None:
    if env.get(name):
        return Account.from_key(_key_bytes(env[name]))
    if dry_run:
        return None
    account = Account.create()
    text = ENV_FILE.read_text(encoding="utf-8") if ENV_FILE.exists() else ""
    with ENV_FILE.open("a", encoding="utf-8") as fh:  # append only; never reorder existing lines
        fh.write(("" if not text or text.endswith("\n") else "\n") + f"{name}=0x{account.key.hex().removeprefix('0x')}\n")
    env[name] = "0x" + account.key.hex().removeprefix("0x")
    print(f"generated {name} (appended to .env) -> {account.address}")
    return account


def _send(w3: Web3, account, tx: dict) -> dict:
    tx = {**tx, "from": account.address, "chainId": HEDERA_TESTNET_CHAIN_ID,
          "nonce": w3.eth.get_transaction_count(account.address), "gasPrice": w3.eth.gas_price}
    tx["gas"] = tx.get("gas") or int(w3.eth.estimate_gas(tx) * 1.3)
    signed = account.sign_transaction(tx)
    tx_hash = w3.eth.send_raw_transaction(signed.raw_transaction)
    receipt = w3.eth.wait_for_transaction_receipt(tx_hash, timeout=180)
    if receipt["status"] != 1:
        raise RuntimeError(f"transaction reverted: 0x{tx_hash.hex().removeprefix('0x')}")
    return receipt


def _call_tx(fn) -> dict:
    return {"to": IDENTITY_REGISTRY, "data": fn._encode_transaction_data()}


def _tx_record(receipt: dict, action: str) -> dict:
    tx_hash = "0x" + receipt["transactionHash"].hex().removeprefix("0x")
    return {"action": action, "tx_hash": tx_hash, "block": receipt["blockNumber"], "hashscan": hashscan_url("transaction", tx_hash)}


def _save(state: dict) -> None:
    state["updated_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    DEPLOYMENTS_FILE.parent.mkdir(parents=True, exist_ok=True)
    DEPLOYMENTS_FILE.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")


def _load_state() -> dict:
    if DEPLOYMENTS_FILE.exists():
        return json.loads(DEPLOYMENTS_FILE.read_text(encoding="utf-8"))
    return {"network": "hedera-testnet", "chain_id": HEDERA_TESTNET_CHAIN_ID, "identity_registry": IDENTITY_REGISTRY,
            "reputation_registry": REPUTATION_REGISTRY, "agent_registry": agent_registry_id(), "agents": {}}


def _fund(w3: Web3, operator, owner: str, dry_run: bool) -> dict | None:
    balance = w3.eth.get_balance(owner)
    if balance >= Web3.to_wei(MIN_OWNER_HBAR, "ether"):
        return None
    print(f"funding {owner} with {FUND_OWNER_HBAR} HBAR (balance {Web3.from_wei(balance, 'ether')})")
    if dry_run:
        return None
    # Fixed gas: the relay under-estimates the lazy (hollow) account creation a first transfer triggers.
    tx = {"to": owner, "value": Web3.to_wei(FUND_OWNER_HBAR, "ether"), "gas": LAZY_CREATE_GAS}
    return _tx_record(_send(w3, operator, tx), "fund_owner")


def sync_agent(w3: Web3, registry, operator, key: str, env: dict[str, str], state: dict, dry_run: bool) -> None:
    owner = _ensure_owner_key(env, OWNER_KEY_ENV[key], dry_run)
    if owner is None:
        print(f"[dry-run] {key}: {OWNER_KEY_ENV[key]} missing; would generate it")
        return
    entry = state["agents"].setdefault(key, {"template": f"agents/{REGISTERED_AGENTS[key]}", "txs": []})
    entry.update(owner=owner.address, owner_env_var=OWNER_KEY_ENV[key])
    if (funded := _fund(w3, operator, owner.address, dry_run)):
        entry["txs"].append(funded)

    agent_id = entry.get("agent_id")
    if agent_id is not None and registry.functions.ownerOf(agent_id).call() != owner.address:
        raise RuntimeError(f"{key}: recorded agent {agent_id} is not owned by {owner.address}; refusing to continue")
    if agent_id is None:
        print(f"{key}: registering new agent")
        if dry_run:
            return
        receipt = _send(w3, owner, _call_tx(registry.functions.register()))
        log = next(lg for lg in receipt["logs"] if lg["address"].lower() == IDENTITY_REGISTRY.lower()
                   and lg["topics"] and bytes(lg["topics"][0]) == bytes(REGISTERED_TOPIC))
        agent_id = int.from_bytes(bytes(log["topics"][1]), "big")
        entry.update(agent_id=agent_id, registered_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
        entry["txs"].append(_tx_record(receipt, "register"))
        _save(state)  # persist the id before anything else can fail
    else:
        print(f"{key}: already registered as agent {agent_id}; skipping register")

    payout_env = PAYOUT_ENV[key]
    render_env = {**env, "OWNER_ADDRESS": owner.address}
    doc = render_registration(load_template(REGISTERED_AGENTS[key]), render_env, agent_id=agent_id)
    uri = to_data_uri(doc)
    field = "payout" if "payout" in doc["scout"] else "payer"  # sellers are paid; the buyer pays
    entry.update(name=doc["name"], agent_uri_scheme="data", agent_uri_sha256=sha256_hex(uri),
                 **{f"{field}_address": doc["scout"][field]["address"],
                    f"{field}_source": payout_env if env.get(payout_env) else "fallback:owner_address"},
                 endpoint_placeholder=bool(doc["scout"].get("endpoint_placeholder")),
                 services=doc["services"], owner_hashscan=hashscan_url("address", owner.address))
    if registry.functions.tokenURI(agent_id).call() == uri:
        print(f"{key}: agentURI already up to date")
    elif dry_run:
        print(f"[dry-run] {key}: would setAgentURI ({len(uri)} chars)")
    else:
        receipt = _send(w3, owner, _call_tx(registry.functions.setAgentURI(agent_id, uri)))
        entry["txs"].append(_tx_record(receipt, "setAgentURI"))
        print(f"{key}: agentURI updated")
    if not dry_run:
        _save(state)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true", help="read chain state only; send nothing, write nothing")
    parser.add_argument("--only", choices=sorted(REGISTERED_AGENTS))
    args = parser.parse_args(argv)

    env = {k: v for k, v in {**dotenv_values(ENV_FILE), **os.environ}.items() if v is not None}
    rpc_url = env.get("HEDERA_RPC_URL") or HEDERA_TESTNET_RPC_URL
    w3 = Web3(Web3.HTTPProvider(rpc_url, request_kwargs={"timeout": 60}))
    if w3.eth.chain_id != HEDERA_TESTNET_CHAIN_ID:
        print(f"refusing: {rpc_url} is chain {w3.eth.chain_id}, not Hedera testnet ({HEDERA_TESTNET_CHAIN_ID})", file=sys.stderr)
        return 2
    if not env.get("HEDERA_OPERATOR_KEY"):
        print("HEDERA_OPERATOR_KEY is not set", file=sys.stderr)
        return 2
    operator = Account.from_key(_key_bytes(env["HEDERA_OPERATOR_KEY"]))
    registry = w3.eth.contract(address=IDENTITY_REGISTRY, abi=IDENTITY_ABI)
    state = _load_state()
    fixture = load_template(UNREGISTERED_FIXTURE)
    state["unregistered_fixtures"] = {"sugar-rush": {
        "name": fixture["name"], "template": f"agents/{UNREGISTERED_FIXTURE}",
        "claimed_agent_id": fixture["scout"]["claimed_agent_id"], "claimed_payout": fixture["scout"]["payout"]["address"],
        "note": "never registered; verify_agent must reject it"}}
    for key in [args.only] if args.only else list(REGISTERED_AGENTS):
        sync_agent(w3, registry, operator, key, env, state, args.dry_run)
    if not args.dry_run:
        _save(state)
        print(f"wrote {DEPLOYMENTS_FILE.relative_to(REPO_ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

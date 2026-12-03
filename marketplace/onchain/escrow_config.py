"""W1 Hedera testnet configuration for the official Commerce Payments escrow.

Testnet only. Secrets are read from the environment (``.env``) and never
logged; helpers here return addresses and IDs, never key material.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DEPLOYMENTS_FILE = ROOT / "deployments" / "hedera-testnet.json"
ABI_DIR = ROOT / "deployments" / "abi"

TESTNET_CHAIN_ID = 296
TESTNET_RPC_URL = "https://testnet.hashio.io/api"
TESTNET_MIRROR_URL = "https://testnet.mirrornode.hedera.com/api/v1"
HASHSCAN = "https://hashscan.io/testnet"

USDC_TOKEN_ID = "0.0.429274"
USDC_EVM_ADDRESS = "0x0000000000000000000000000000000000068cda"
USDC_DECIMALS = 6


class ConfigError(RuntimeError):
    pass


def load_dotenv_if_present() -> None:
    try:
        from dotenv import load_dotenv
    except ImportError:  # pragma: no cover
        return
    load_dotenv(ROOT / ".env", override=False)


def require_testnet() -> None:
    network = os.environ.get("HEDERA_NETWORK", "testnet").strip().lower()
    if network != "testnet":
        raise ConfigError(f"W1 escrow tooling is testnet-only; HEDERA_NETWORK={network!r}")
    rpc = os.environ.get("HEDERA_RPC_URL", TESTNET_RPC_URL)
    if "testnet" not in rpc:
        raise ConfigError("HEDERA_RPC_URL must point at Hedera testnet")


def usdc_units(amount: str | int | float) -> int:
    """Convert a decimal USDC amount to 6-decimal base units, exactly."""
    from decimal import Decimal

    value = Decimal(str(amount)) * (10**USDC_DECIMALS)
    if value != value.to_integral_value() or value < 0:
        raise ValueError(f"Invalid USDC amount: {amount}")
    return int(value)


def account_num_to_evm(account_id: str) -> str:
    """Long-zero EVM address for a Hedera entity ID (0.0.N)."""
    shard, realm, num = (int(p) for p in account_id.split("."))
    return "0x" + shard.to_bytes(4, "big").hex() + realm.to_bytes(8, "big").hex() + num.to_bytes(8, "big").hex()


@dataclass(frozen=True)
class HederaAccount:
    account_id: str
    private_key_hex: str  # never print

    def __repr__(self) -> str:  # keep keys out of logs/tracebacks
        return f"HederaAccount({self.account_id!r}, key=<redacted>)"

    @property
    def evm_address(self) -> str:
        from eth_account import Account

        return Account.from_key(_normalise_key(self.private_key_hex)).address


def _normalise_key(raw: str) -> str:
    raw = raw.strip()
    if raw.startswith("0x"):
        raw = raw[2:]
    # DER-encoded secp256k1 private keys end with the raw 32-byte scalar.
    if len(raw) > 64 and raw.startswith("3030020100300706052b8104000a04220420"):
        raw = raw[-64:]
    if len(raw) != 64:
        raise ConfigError("Expected a raw 32-byte ECDSA private key in hex")
    return "0x" + raw


def account_from_env(prefix: str) -> HederaAccount:
    """Read ``{prefix}_ID`` / ``{prefix}_KEY`` (e.g. HEDERA_OPERATOR)."""
    load_dotenv_if_present()
    account_id = os.environ.get(f"{prefix}_ID", "").strip()
    key = os.environ.get(f"{prefix}_KEY", "").strip()
    if not account_id or not key:
        raise ConfigError(f"{prefix}_ID and {prefix}_KEY must be set in .env")
    return HederaAccount(account_id, _normalise_key(key))


def load_deployment(path: Path = DEPLOYMENTS_FILE) -> dict:
    if not path.exists():
        raise ConfigError(f"No deployment record at {path}")
    data = json.loads(path.read_text())
    if data.get("chainId") != TESTNET_CHAIN_ID:
        raise ConfigError("Deployment record is not for Hedera testnet (296)")
    return data


def load_abi(name: str) -> list:
    return json.loads((ABI_DIR / f"{name}.json").read_text())

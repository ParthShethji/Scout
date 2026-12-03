"""ERC-8004 agent verification against the shared Hedera testnet registries (W2).

``verify_agent`` reads the Identity Registry, decodes the agent's registration
file, checks its binding and (optionally) its payout address, and reads the
Reputation Registry. It never reports ``verified=True`` unless every identity
check passed on data actually read from chain; RPC failures produce
``status="error"``. Not wired into discovery yet (later integration step).
"""

from __future__ import annotations

import os
from decimal import Decimal
from typing import Any, Callable, Literal

import httpx
from eth_abi import decode, encode
from eth_utils import function_signature_to_4byte_selector, is_address, to_checksum_address
from pydantic import BaseModel, Field

from .identity_registration import (
    HEDERA_TESTNET_CHAIN_ID,
    HEDERA_TESTNET_RPC_URL,
    IDENTITY_REGISTRY,
    REGISTRATION_TYPE,
    REPUTATION_REGISTRY,
    agent_registry_id,
    decode_data_uri,
    hashscan_url,
)

MAX_REGISTRATION_BYTES = 64 * 1024
ERC721_NONEXISTENT_TOKEN = "0x7e273289"  # ERC721NonexistentToken(uint256)


class RpcError(RuntimeError):
    """Transport, HTTP or node failure: the answer is unknown, not negative."""


class ContractRevert(RuntimeError):
    def __init__(self, message: str, data: str = "") -> None:
        super().__init__(message)
        self.data = data


def _selector(signature: str) -> bytes:
    return function_signature_to_4byte_selector(signature)


class HederaRpc:
    """Minimal JSON-RPC ``eth_call`` client (Hedera JSON-RPC relay)."""

    def __init__(self, url: str | None = None, *, timeout: float = 10.0, client: httpx.Client | None = None) -> None:
        self.url = url or os.environ.get("HEDERA_RPC_URL") or HEDERA_TESTNET_RPC_URL
        self._client = client or httpx.Client(timeout=timeout)

    def _request(self, method: str, params: list[Any]) -> Any:
        try:
            response = self._client.post(self.url, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
            response.raise_for_status()
            body = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise RpcError(f"{method} failed: {type(exc).__name__}: {exc}") from exc
        if "error" in body:
            err = body["error"] or {}
            message = str(err.get("message", ""))
            if err.get("code") == 3 or "revert" in message.lower():
                raise ContractRevert(message, str(err.get("data") or ""))
            raise RpcError(f"{method} error {err.get('code')}: {message}")
        return body.get("result")

    def chain_id(self) -> int:
        return int(self._request("eth_chainId", []), 16)

    def call(self, to: str, data: bytes) -> bytes:
        result = self._request("eth_call", [{"to": to, "data": "0x" + data.hex()}, "latest"])
        if not isinstance(result, str) or not result.startswith("0x"):
            raise RpcError(f"eth_call returned unexpected result {result!r}")
        return bytes.fromhex(result[2:])


class RegistryReader:
    """Typed reads of the ERC-8004 v2.0.0 Identity and Reputation registries."""

    def __init__(self, rpc: HederaRpc, identity: str = IDENTITY_REGISTRY, reputation: str = REPUTATION_REGISTRY) -> None:
        self.rpc, self.identity, self.reputation = rpc, identity, reputation

    def _call(self, to: str, sig: str, arg_types: list[str], args: list[Any], out: list[str]) -> tuple[Any, ...]:
        raw = self.rpc.call(to, _selector(sig) + encode(arg_types, args))
        try:
            return decode(out, raw)
        except Exception as exc:  # malformed return data is a node/contract problem, not a "no"
            raise RpcError(f"cannot decode {sig} result: {exc}") from exc

    def owner_of(self, agent_id: int) -> str | None:
        try:
            (owner,) = self._call(self.identity, "ownerOf(uint256)", ["uint256"], [agent_id], ["address"])
        except ContractRevert as exc:
            if exc.data.startswith(ERC721_NONEXISTENT_TOKEN):
                return None
            raise
        return to_checksum_address(owner)

    def token_uri(self, agent_id: int) -> str:
        return self._call(self.identity, "tokenURI(uint256)", ["uint256"], [agent_id], ["string"])[0]

    def agent_wallet(self, agent_id: int) -> str | None:
        (wallet,) = self._call(self.identity, "getAgentWallet(uint256)", ["uint256"], [agent_id], ["address"])
        return None if int(wallet, 16) == 0 else to_checksum_address(wallet)

    def clients(self, agent_id: int) -> list[str]:
        (items,) = self._call(self.reputation, "getClients(uint256)", ["uint256"], [agent_id], ["address[]"])
        return [to_checksum_address(a) for a in items]

    def summary(self, agent_id: int, clients: list[str]) -> tuple[int, int, int]:
        return self._call(
            self.reputation,
            "getSummary(uint256,address[],string,string)",
            ["uint256", "address[]", "string", "string"],
            [agent_id, clients, "", ""],
            ["uint64", "int128", "uint8"],
        )


class ReputationSummary(BaseModel):
    available: bool
    count: int = 0
    value: Decimal | None = None
    clients: list[str] = Field(default_factory=list)
    error: str | None = None


class AgentVerification(BaseModel):
    agent_id: int
    status: Literal["verified", "rejected", "error"]
    verified: bool
    reasons: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    agent_registry: str = agent_registry_id()
    owner: str | None = None
    agent_wallet: str | None = None
    agent_uri_scheme: str | None = None
    name: str | None = None
    description: str | None = None
    role: str | None = None
    categories: list[str] = Field(default_factory=list)
    region: dict[str, Any] | None = None
    x402_endpoint: str | None = None
    payout_address: str | None = None
    active: bool | None = None
    reputation: ReputationSummary | None = None
    hashscan_url: str = hashscan_url("contract", IDENTITY_REGISTRY)


Fetcher = Callable[[str], dict[str, Any]]


def fetch_registration(uri: str, *, client: httpx.Client | None = None) -> dict[str, Any]:
    """Resolve an agentURI. ``data:`` is decoded locally; ``https:`` is fetched (size-capped)."""
    if uri.startswith("data:"):
        return decode_data_uri(uri)
    if uri.startswith("https://"):
        http = client or httpx.Client(timeout=10.0, follow_redirects=False)
        try:
            response = http.get(uri)
            response.raise_for_status()
        except httpx.HTTPError as exc:
            raise RpcError(f"registration fetch failed: {type(exc).__name__}") from exc
        if len(response.content) > MAX_REGISTRATION_BYTES:
            raise ValueError("registration file too large")
        doc = response.json()
        if not isinstance(doc, dict):
            raise ValueError("registration file is not a JSON object")
        return doc
    raise ValueError(f"unsupported agentURI scheme {uri.split(':', 1)[0]!r}")


def _read_reputation(reader: RegistryReader, agent_id: int) -> ReputationSummary:
    try:
        clients = reader.clients(agent_id)
        if not clients:  # getSummary reverts on an empty client list
            return ReputationSummary(available=True)
        count, value, decimals = reader.summary(agent_id, clients)
        scaled = Decimal(value).scaleb(-decimals) if count else None
        return ReputationSummary(available=True, count=count, value=scaled, clients=clients)
    except (RpcError, ContractRevert) as exc:
        return ReputationSummary(available=False, error=str(exc))


def _error(agent_id: int, reason: str, **fields: Any) -> AgentVerification:
    return AgentVerification(agent_id=agent_id, status="error", verified=False, reasons=[reason], **fields)


def verify_agent(
    agent_id: int,
    expected_payout: str | None = None,
    *,
    reader: RegistryReader | None = None,
    fetch: Fetcher | None = None,
    check_chain: bool = True,
) -> AgentVerification:
    """Verify an ERC-8004 agent on the Hedera testnet Identity Registry."""
    if isinstance(agent_id, bool) or not isinstance(agent_id, int) or agent_id < 0:
        return AgentVerification(agent_id=-1, status="rejected", verified=False, reasons=[f"invalid agent id {agent_id!r}"])
    reader = reader or RegistryReader(HederaRpc())
    fetch = fetch or fetch_registration
    reasons: list[str] = []
    warnings: list[str] = []
    try:
        if check_chain and (chain := reader.rpc.chain_id()) != HEDERA_TESTNET_CHAIN_ID:
            return _error(agent_id, f"RPC is chain {chain}, expected Hedera testnet {HEDERA_TESTNET_CHAIN_ID}")
        owner = reader.owner_of(agent_id)
        if owner is None:
            return AgentVerification(agent_id=agent_id, status="rejected", verified=False,
                                     reasons=["agent is not registered in the ERC-8004 Identity Registry"])
        uri = reader.token_uri(agent_id)
        wallet = reader.agent_wallet(agent_id)
    except (RpcError, ContractRevert) as exc:
        return _error(agent_id, f"identity registry read failed: {exc}")

    result: dict[str, Any] = {"owner": owner, "agent_wallet": wallet,
                              "agent_uri_scheme": uri.split(":", 1)[0] if uri else None}
    if not uri:
        return AgentVerification(agent_id=agent_id, status="rejected", verified=False,
                                 reasons=["agent has no registration file (empty agentURI)"], **result)
    try:
        doc = fetch(uri)
    except RpcError as exc:
        return _error(agent_id, str(exc), **result)
    except (ValueError, TypeError) as exc:
        return AgentVerification(agent_id=agent_id, status="rejected", verified=False,
                                 reasons=[f"registration file unreadable: {exc}"], **result)

    scout = doc.get("scout") if isinstance(doc.get("scout"), dict) else {}
    services = doc.get("services") if isinstance(doc.get("services"), list) else []
    x402 = next((s.get("endpoint") for s in services if isinstance(s, dict) and s.get("name") == "x402-quote"), None)
    payout = (scout.get("payout") or {}).get("address") if isinstance(scout.get("payout"), dict) else None
    result.update(name=doc.get("name"), description=doc.get("description"), role=scout.get("role"),
                  categories=[c for c in (scout.get("categories") if isinstance(scout.get("categories"), list) else []) if isinstance(c, str)],
                  region=scout.get("region") if isinstance(scout.get("region"), dict) else None,
                  x402_endpoint=x402, active=doc.get("active"))

    if doc.get("type") != REGISTRATION_TYPE:
        reasons.append("registration file type is not ERC-8004 registration-v1")
    registry = agent_registry_id().lower()
    bindings = doc.get("registrations") if isinstance(doc.get("registrations"), list) else []
    if not any(isinstance(b, dict) and b.get("agentId") == agent_id and str(b.get("agentRegistry", "")).lower() == registry
               for b in bindings):
        reasons.append("registration file is not bound to this agentId on this registry")
    if doc.get("active") is not True:
        reasons.append("registration file marks the agent inactive")
    if payout is not None:
        if is_address(payout):
            payout = to_checksum_address(payout)
            result["payout_address"] = payout
            if wallet and payout != wallet:
                warnings.append("payout address differs from the on-chain agentWallet")
        else:
            reasons.append("registration payout address is malformed")
    if expected_payout is not None:
        if not is_address(expected_payout):
            reasons.append("expected payout address is malformed")
        elif payout is None or not is_address(payout):
            reasons.append("registration file has no payout address to match the escrow recipient")
        elif payout != to_checksum_address(expected_payout):
            reasons.append("payout address does not match the expected escrow recipient")

    reputation = _read_reputation(reader, agent_id)
    if not reputation.available:
        warnings.append("reputation registry unavailable")
    status = "verified" if not reasons else "rejected"
    return AgentVerification(agent_id=agent_id, status=status, verified=not reasons, reasons=reasons,
                             warnings=warnings, reputation=reputation, **result)

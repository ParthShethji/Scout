"""ERC-8004 deal feedback on the shared Hedera testnet Reputation Registry (Day 4).

After a deal is RELEASED (escrow captured), the Scout buyer agent (205) rates the seller's agent
(e.g. Crumbs & Co. = 206). Interface checked against the deployed implementation (selectors present in
the proxy's implementation bytecode, ``getVersion() == "2.0.0"``) and the official
``erc-8004/erc-8004-contracts`` ``ReputationRegistryUpgradeable.sol``:

  giveFeedback(uint256 agentId, int128 value, uint8 valueDecimals, string tag1, string tag2,
               string endpoint, string feedbackURI, bytes32 feedbackHash)

No ``feedbackAuth`` signature is needed: any address that is not the target agent's owner or approved
operator may call it ("Self-feedback not allowed"); ``msg.sender`` becomes the feedback's client. We sign
with the owner key of agent 205 (``ERC8004_BUYER_OWNER_KEY``), so the client address is agent 205's
on-chain identity.

Public-safe content only: score (0-100), fixed tags, and ``deal_ref`` = a salted SHA-256 prefix of the
deal ID. No amounts, no addresses of people, no free text. The deal reference is also ``tag2``, which
``readFeedback`` returns, so idempotency is checked on chain (and optionally in the events table).
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
from datetime import datetime, timezone
from typing import Any

from eth_utils import keccak, to_checksum_address

from marketplace.onchain.escrow_config import (
    HASHSCAN, TESTNET_CHAIN_ID, TESTNET_RPC_URL, ConfigError, HederaAccount, _normalise_key,
    load_dotenv_if_present, require_testnet,
)
from marketplace.onchain.identity_registration import REPUTATION_REGISTRY

BUYER_AGENT_ID = 205
FEEDBACK_TAG = "scout-deal"
FEEDBACK_TYPE = "scout-deal-feedback-v1"
SIGNER_ENV = "ERC8004_BUYER_OWNER_KEY"
EVENT_KIND = "reputation.feedback"
GAS_MARGIN = 1.4

REPUTATION_ABI = [
    {"type": "function", "name": "giveFeedback", "stateMutability": "nonpayable", "outputs": [],
     "inputs": [{"name": "agentId", "type": "uint256"}, {"name": "value", "type": "int128"},
                {"name": "valueDecimals", "type": "uint8"}, {"name": "tag1", "type": "string"},
                {"name": "tag2", "type": "string"}, {"name": "endpoint", "type": "string"},
                {"name": "feedbackURI", "type": "string"}, {"name": "feedbackHash", "type": "bytes32"}]},
    {"type": "function", "name": "getLastIndex", "stateMutability": "view",
     "inputs": [{"name": "agentId", "type": "uint256"}, {"name": "clientAddress", "type": "address"}],
     "outputs": [{"name": "", "type": "uint64"}]},
    {"type": "function", "name": "readFeedback", "stateMutability": "view",
     "inputs": [{"name": "agentId", "type": "uint256"}, {"name": "clientAddress", "type": "address"},
                {"name": "feedbackIndex", "type": "uint64"}],
     "outputs": [{"name": "value", "type": "int128"}, {"name": "valueDecimals", "type": "uint8"},
                 {"name": "tag1", "type": "string"}, {"name": "tag2", "type": "string"},
                 {"name": "isRevoked", "type": "bool"}]},
    {"type": "function", "name": "getSummary", "stateMutability": "view",
     "inputs": [{"name": "agentId", "type": "uint256"}, {"name": "clientAddresses", "type": "address[]"},
                {"name": "tag1", "type": "string"}, {"name": "tag2", "type": "string"}],
     "outputs": [{"name": "count", "type": "uint64"}, {"name": "summaryValue", "type": "int128"},
                 {"name": "summaryValueDecimals", "type": "uint8"}]},
    {"type": "function", "name": "getClients", "stateMutability": "view",
     "inputs": [{"name": "agentId", "type": "uint256"}], "outputs": [{"name": "", "type": "address[]"}]},
]


class FeedbackError(RuntimeError):
    """Feedback could not be given (deal not released, bad score, or the registry refused)."""


def deal_ref(deal_id: str) -> str:
    """Public, non-reversible reference to a deal (no amounts, no parties)."""
    if not deal_id:
        raise ValueError("deal_id is required")
    return "deal:" + hashlib.sha256(b"scout:erc8004:feedback:" + deal_id.encode()).hexdigest()[:32]


def feedback_document(ref: str, score: int, seller_agent_id: int, buyer_agent_id: int = BUYER_AGENT_ID) -> dict:
    """The public feedback file (stored inline as a data: URI; hashed into ``feedbackHash``)."""
    return {"type": FEEDBACK_TYPE, "deal_ref": ref, "score": score, "scale": "0-100",
            "outcome": "released", "settlement": "escrow-capture", "network": "hedera-testnet",
            "agentId": seller_agent_id, "clientAgentId": buyer_agent_id}


def _encode_document(doc: dict) -> tuple[str, bytes]:
    canonical = json.dumps(doc, sort_keys=True, separators=(",", ":")).encode()
    return "data:application/json;base64," + base64.b64encode(canonical).decode(), keccak(canonical)


def signer_from_env(env=os.environ) -> HederaAccount:
    """Agent 205's owner key (the feedback client). Never logged: HederaAccount redacts it."""
    load_dotenv_if_present()
    raw = env.get(SIGNER_ENV, "").strip()
    if not raw:
        raise ConfigError(f"{SIGNER_ENV} must be set in .env to give feedback as agent {BUYER_AGENT_ID}")
    return HederaAccount(f"erc8004-agent-{BUYER_AGENT_ID}-owner", _normalise_key(raw))


class ReputationClient:
    """web3 client for the ERC-8004 v2.0.0 Reputation Registry on Hedera testnet."""

    def __init__(self, registry: str = REPUTATION_REGISTRY, rpc_url: str = TESTNET_RPC_URL, w3=None):
        require_testnet()
        from web3 import Web3

        self.w3 = w3 or Web3(Web3.HTTPProvider(rpc_url, request_kwargs={"timeout": 60}))
        self.contract = self.w3.eth.contract(address=to_checksum_address(registry), abi=REPUTATION_ABI)

    def last_index(self, agent_id: int, client: str) -> int:
        return self.contract.functions.getLastIndex(agent_id, to_checksum_address(client)).call()

    def read_feedback(self, agent_id: int, client: str, index: int) -> tuple:
        return tuple(self.contract.functions.readFeedback(agent_id, to_checksum_address(client), index).call())

    def clients(self, agent_id: int) -> list[str]:
        return [to_checksum_address(a) for a in self.contract.functions.getClients(agent_id).call()]

    def summary(self, agent_id: int, clients: list[str], tag1: str = "", tag2: str = "") -> tuple:
        return tuple(self.contract.functions.getSummary(agent_id, clients, tag1, tag2).call())

    def give(self, signer: HederaAccount, agent_id: int, value: int, decimals: int, tag1: str, tag2: str,
             endpoint: str, uri: str, feedback_hash: bytes) -> dict:
        from eth_account import Account

        account = Account.from_key(signer.private_key_hex)
        fn = self.contract.functions.giveFeedback(agent_id, value, decimals, tag1, tag2, endpoint, uri, feedback_hash)
        try:
            fn.call({"from": account.address})  # surfaces "Self-feedback not allowed" etc. without gas
        except Exception as exc:
            raise FeedbackError(f"giveFeedback would revert: {exc}") from exc
        gas = min(max(int(fn.estimate_gas({"from": account.address}) * GAS_MARGIN), 200_000), 1_500_000)
        tx = fn.build_transaction({"from": account.address, "chainId": TESTNET_CHAIN_ID, "gas": gas,
                                   "gasPrice": self.w3.eth.gas_price,
                                   "nonce": self.w3.eth.get_transaction_count(account.address)})
        tx_hash = self.w3.eth.send_raw_transaction(account.sign_transaction(tx).raw_transaction)
        receipt = self.w3.eth.wait_for_transaction_receipt(tx_hash, timeout=120)
        result = {"txHash": "0x" + tx_hash.hex().removeprefix("0x"), "status": receipt.status,
                  "gasUsed": receipt.gasUsed, "blockNumber": receipt.blockNumber}
        if receipt.status != 1:
            raise FeedbackError(f"giveFeedback reverted on-chain (tx {result['txHash']})")
        return result


def find_feedback(client: Any, agent_id: int, client_address: str, ref: str) -> dict | None:
    """The non-revoked feedback this client gave ``agent_id`` for ``ref`` (tag2), newest first."""
    for index in range(int(client.last_index(agent_id, client_address)), 0, -1):
        value, decimals, tag1, tag2, revoked = client.read_feedback(agent_id, client_address, index)
        if tag2 == ref and tag1 == FEEDBACK_TAG and not revoked:
            return {"feedback_index": index, "value": int(value), "value_decimals": int(decimals),
                    "tag1": tag1, "tag2": tag2}
    return None


def give_feedback(deal: dict, score: int, *, seller_agent_id: int, client: Any = None,
                  signer: HederaAccount | None = None, db=None, now: datetime | None = None,
                  endpoint: str = "") -> dict:
    """Rate the seller of a RELEASED deal once. Idempotent per ``deal_id``.

    Skips (``status="already_given"``) when the events table (if ``db`` is given) or the registry
    already holds this deal's feedback from our client. Returns public data only.
    """
    if deal.get("state") != "RELEASED":
        raise FeedbackError(f"feedback is only given after release (deal state {deal.get('state')!r})")
    if isinstance(score, bool) or not isinstance(score, int) or not 0 <= score <= 100:
        raise FeedbackError("score must be an integer 0-100")
    if isinstance(seller_agent_id, bool) or not isinstance(seller_agent_id, int) or seller_agent_id < 0:
        raise FeedbackError("seller_agent_id must be a non-negative integer")
    ref = deal_ref(deal["deal_id"])
    if db is not None:
        recorded = _recorded(db, deal["deal_id"])
        if recorded:
            return {**recorded, "status": "already_given", "source": "events"}
    signer = signer or signer_from_env()
    client = client or ReputationClient()
    client_address = signer.evm_address
    base = {"deal_id": deal["deal_id"], "deal_ref": ref, "agent_id": seller_agent_id,
            "client_agent_id": BUYER_AGENT_ID, "client_address": client_address,
            "registry": REPUTATION_REGISTRY, "score": score}
    existing = find_feedback(client, seller_agent_id, client_address, ref)
    if existing:
        result = {**base, **existing, "status": "already_given", "source": "chain"}
    else:
        uri, digest = _encode_document(feedback_document(ref, score, seller_agent_id))
        tx = client.give(signer, seller_agent_id, score, 0, FEEDBACK_TAG, ref, endpoint, uri, digest)
        found = find_feedback(client, seller_agent_id, client_address, ref)
        if not found:
            raise FeedbackError("feedback transaction succeeded but readFeedback does not show it")
        result = {**base, **found, "status": "given", "source": "chain", "feedback_hash": "0x" + digest.hex(),
                  "tx": {**tx, "hashscan": f"{HASHSCAN}/transaction/{tx['txHash']}"}}
    if db is not None:
        _record(db, deal["deal_id"], result, now or datetime.now(timezone.utc))
    return result


def reputation_summary(agent_id: int, client: Any = None, tag1: str = "") -> dict:
    """Read-back: clients, count and average score (``getSummary`` over every client)."""
    client = client or ReputationClient()
    clients = client.clients(agent_id)
    if not clients:  # getSummary reverts with an empty client list
        return {"agent_id": agent_id, "count": 0, "value": None, "clients": []}
    count, value, decimals = client.summary(agent_id, clients, tag1, "")
    return {"agent_id": agent_id, "count": int(count), "clients": clients,
            "value": str(int(value) / 10**int(decimals)) if count else None, "tag1": tag1}


def seller_agent_id_for_listing(c, listing_id: str) -> int | None:
    """ERC-8004 agent ID of the seller behind a listing (None for sellers without one)."""
    from marketplace.sellers.registry import SELLERS

    row = c.one("SELECT agent_id FROM listings WHERE listing_id=?", (listing_id,))
    record = SELLERS.get(row["agent_id"]) if row else None
    return getattr(record, "agent_id", None) if record else None


def _recorded(db, deal_id: str) -> dict | None:
    from marketplace.db import loads

    with db.tx() as c:
        row = c.one("SELECT payload FROM events WHERE aggregate_id=? AND kind=?", (deal_id, EVENT_KIND))
    return loads(row["payload"]) if row else None


def _record(db, deal_id: str, result: dict, now: datetime) -> None:
    from marketplace.db import event

    public = {k: v for k, v in result.items() if k not in ("client_address", "source")}
    with db.tx() as c:
        if not c.one("SELECT 1 FROM events WHERE aggregate_id=? AND kind=?", (deal_id, EVENT_KIND)):
            event(c, deal_id, EVENT_KIND, public, now)

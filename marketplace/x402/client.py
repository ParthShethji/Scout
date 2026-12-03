"""Buyer side: pay a seller's x402 quote fee with a pre-signed Hedera transfer.

``pay_and_fetch_quote`` posts the request, and on HTTP 402 picks the Hedera
``exact`` USDC requirement, checks it against a spend cap, has the payer sign a
``TransferTransaction`` (payer -> payTo, fee payer = facilitator), and retries
once with ``PAYMENT-SIGNATURE``. The payer's key never leaves the process; the
facilitator only adds its fee-payer signature and submits.
"""
from __future__ import annotations

import base64
from dataclasses import dataclass
from typing import Protocol

import httpx

from marketplace.onchain.escrow_config import USDC_TOKEN_ID, HederaAccount, usdc_units
from marketplace.x402.protocol import (HEADER_REQUIRED, HEADER_RESPONSE, HEADER_SIGNATURE, NETWORK, SCHEME,
                                       X402_VERSION, X402Error, decode_header, encode_header, hashscan_tx_url)

DEFAULT_MAX_FEE_USDC = "0.01"
SECP256K1_N = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141


def low_s(signature: bytes) -> bytes:
    """Canonical (low-s) form of a 64-byte r||s secp256k1 signature.

    hiero-sdk-python 0.3.0 emits random-s signatures. Consensus nodes accept them,
    but facilitators verifying with the JS SDK (noble, lowS) reject high-s ones
    as ``invalid_exact_hedera_payload_signature_invalid``.
    """
    r, s = signature[:32], int.from_bytes(signature[32:], "big")
    return r + (SECP256K1_N - s if s > SECP256K1_N // 2 else s).to_bytes(32, "big")


class X402Payer(Protocol):
    account_id: str

    def sign_payment(self, requirements: dict) -> str:
        """Base64 of a payer-signed, frozen TransferTransaction meeting ``requirements``."""


@dataclass(frozen=True)
class HederaX402Payer:
    """Signs exact-scheme HTS/HBAR transfers with a Hedera ECDSA key (hiero SDK)."""

    account: HederaAccount

    @property
    def account_id(self) -> str:
        return self.account.account_id

    def sign_payment(self, requirements: dict) -> str:
        from hiero_sdk_python import AccountId, Client, Network, PrivateKey, TokenId, TransactionId, TransferTransaction

        if requirements.get("network") != NETWORK:
            raise X402Error("unsupported_network", "this payer only signs Hedera testnet payments")
        amount = int(requirements["amount"])
        if amount <= 0:
            raise X402Error("invalid_amount", "amount must be positive")
        payer, pay_to = AccountId.from_string(self.account_id), AccountId.from_string(requirements["payTo"])
        fee_payer = AccountId.from_string(requirements["extra"]["feePayer"])
        tx = TransferTransaction()
        if requirements["asset"] == "0.0.0":
            tx.add_hbar_transfer(payer, -amount).add_hbar_transfer(pay_to, amount)
        else:
            token = TokenId.from_string(requirements["asset"])
            tx.add_token_transfer(token, payer, -amount).add_token_transfer(token, pay_to, amount)
        tx.set_transaction_id(TransactionId.generate(fee_payer))
        client = Client(Network("testnet"))  # only used for the node list; no operator, nothing is sent
        try:
            tx.freeze_with(client)
            key = PrivateKey.from_string_ecdsa(self.account.private_key_hex.removeprefix("0x"))
            tx.sign_with(key.public_key(), lambda body: low_s(key.sign(body)))
            return base64.b64encode(tx.to_bytes()).decode()
        finally:
            close = getattr(client, "close", None)
            if callable(close):
                close()


@dataclass(frozen=True)
class PaidQuote:
    quote: dict
    body: dict
    settlement: dict
    amount_units: int

    @property
    def transaction_id(self) -> str:
        return self.settlement.get("transaction") or self.settlement.get("transactionId") or ""

    @property
    def hashscan(self) -> str:
        return hashscan_tx_url(self.transaction_id)


def select_requirement(payment_required: dict, max_units: int, asset: str = USDC_TOKEN_ID) -> dict:
    for option in payment_required.get("accepts", []):
        if (option.get("scheme"), option.get("network"), option.get("asset")) != (SCHEME, NETWORK, asset):
            continue
        if not (option.get("extra") or {}).get("feePayer"):
            continue
        if int(option.get("amount", 0)) > max_units:
            raise X402Error("fee_above_cap", f"seller asks {option['amount']} units; cap is {max_units}")
        return option
    raise X402Error("no_acceptable_requirement", "no exact Hedera testnet USDC option offered")


def pay_and_fetch_quote(url: str, body: dict, payer: X402Payer, *, max_fee_usdc: str = DEFAULT_MAX_FEE_USDC,
                        http: httpx.Client | None = None, timeout: float = 60.0) -> PaidQuote:
    """POST ``body`` to an x402 quote URL, paying at most ``max_fee_usdc``. Returns the quote + settlement."""
    client = http or httpx.Client(timeout=timeout)
    try:
        first = client.post(url, json=body)
        if first.status_code != 402:
            first.raise_for_status()
            raise X402Error("payment_not_requested", f"expected HTTP 402, got {first.status_code}")
        header = first.headers.get(HEADER_REQUIRED)
        required = decode_header(header) if header else (first.json().get("detail") or {})
        requirement = select_requirement(required, usdc_units(max_fee_usdc))
        payload = {"x402Version": X402_VERSION, "resource": required.get("resource"), "accepted": requirement,
                   "payload": {"transaction": payer.sign_payment(requirement)}}
        paid = client.post(url, json=body, headers={HEADER_SIGNATURE: encode_header(payload)})
        if paid.status_code != 200:
            raise X402Error("payment_rejected", f"seller answered HTTP {paid.status_code}: {paid.text[:300]}")
        settlement_header = paid.headers.get(HEADER_RESPONSE)
        if not settlement_header:
            raise X402Error("missing_settlement", f"no {HEADER_RESPONSE} header on paid response")
        settlement = decode_header(settlement_header)
        if not settlement.get("success"):
            raise X402Error("settlement_failed", str(settlement.get("errorReason")))
        data = paid.json()
        return PaidQuote(quote=data.get("quote", data), body=data, settlement=settlement,
                         amount_units=int(requirement["amount"]))
    finally:
        if http is None:
            client.close()


def x402_quote_fetcher(base_url: str, payer: X402Payer, *, http: httpx.Client | None = None,
                       max_fee_usdc: str = DEFAULT_MAX_FEE_USDC):
    """``quote_fetcher`` for ``SellerDesk``: buys each seller quote over x402 from ``base_url``."""
    def fetch(seller_id: str, request: dict) -> dict:
        paid = pay_and_fetch_quote(f"{base_url.rstrip('/')}/x402/sellers/{seller_id}/quote", request, payer,
                                   max_fee_usdc=max_fee_usdc, http=http)
        return {"quote": paid.quote, "payment": {"transaction_id": paid.transaction_id, "usdc_units": paid.amount_units,
                                                 "network": "hedera-testnet", "hashscan": paid.hashscan}}
    return fetch

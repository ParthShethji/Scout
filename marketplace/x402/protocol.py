"""x402 v2 wire format for the Hedera ``exact`` scheme, plus a facilitator client.

Spec: github.com/coinbase/x402 (specs/x402-specification-v2.md,
specs/transports-v2/http.md, specs/schemes/exact/scheme_exact_hedera.md).

HTTP transport (v2): the server answers 402 with a base64 ``PAYMENT-REQUIRED``
header; the client retries with a base64 ``PAYMENT-SIGNATURE`` header holding a
``PaymentPayload`` whose ``payload.transaction`` is a base64, partially signed
Hedera ``TransferTransaction`` (payer-signed, ``transactionId.accountId`` =
facilitator fee payer). The server forwards it to the facilitator's ``/verify``
and ``/settle``; the settlement is returned in a base64 ``PAYMENT-RESPONSE``.
"""
from __future__ import annotations

import base64
import json
import os
from dataclasses import dataclass
from typing import Any, Protocol

import httpx

from marketplace.onchain.escrow_config import HASHSCAN, USDC_TOKEN_ID, usdc_units

X402_VERSION = 2
SCHEME = "exact"
NETWORK = "hedera:testnet"
DEFAULT_FACILITATOR_URL = "https://api.testnet.blocky402.com"
HEADER_REQUIRED = "PAYMENT-REQUIRED"
HEADER_SIGNATURE = "PAYMENT-SIGNATURE"
HEADER_RESPONSE = "PAYMENT-RESPONSE"
LEGACY_HEADER_SIGNATURE = "X-PAYMENT"  # v1 name; accepted on input only
QUOTE_FEE_USDC = "0.01"
MAX_TIMEOUT_SECONDS = 120  # Hedera transactions are valid for 120 s by default


class X402Error(RuntimeError):
    """Payment could not be verified or settled (``reason`` is machine-readable)."""

    def __init__(self, reason: str, message: str = ""):
        super().__init__(message or reason)
        self.reason = reason


def encode_header(obj: dict) -> str:
    return base64.b64encode(json.dumps(obj, separators=(",", ":")).encode()).decode()


def decode_header(value: str) -> dict:
    try:
        decoded = json.loads(base64.b64decode(value, validate=True))
    except Exception as exc:
        raise X402Error("invalid_payload", "payment header is not base64 JSON") from exc
    if not isinstance(decoded, dict):
        raise X402Error("invalid_payload", "payment header must encode a JSON object")
    return decoded


def payment_requirements(price_usdc: str | int | float, pay_to: str, fee_payer: str,
                         asset: str = USDC_TOKEN_ID, network: str = NETWORK) -> dict:
    """``PaymentRequirements`` for an exact HTS payment (amount in token base units)."""
    return {"scheme": SCHEME, "network": network, "amount": str(usdc_units(price_usdc)), "asset": asset,
            "payTo": pay_to, "maxTimeoutSeconds": MAX_TIMEOUT_SECONDS, "extra": {"feePayer": fee_payer}}


def payment_required(requirements: dict, resource_url: str, description: str, error: str) -> dict:
    return {"x402Version": X402_VERSION, "error": error,
            "resource": {"url": resource_url, "description": description, "mimeType": "application/json"},
            "accepts": [requirements]}


def hashscan_tx_url(transaction_id: str) -> str:
    """``0.0.N@secs.nanos`` -> HashScan link (``0.0.N-secs-nanos``)."""
    if "@" in transaction_id:
        account, valid_start = transaction_id.split("@", 1)
        transaction_id = f"{account}-{valid_start.replace('.', '-')}"
    return f"{HASHSCAN}/transaction/{transaction_id}"


class Facilitator(Protocol):
    def fee_payer(self, network: str = NETWORK) -> str: ...
    def verify(self, payload: dict, requirements: dict) -> dict: ...
    def settle(self, payload: dict, requirements: dict) -> dict: ...


@dataclass
class HttpFacilitator:
    """Remote facilitator (Blocky402 by default). No API key."""

    base_url: str = ""
    timeout: float = 30.0
    http: httpx.Client | None = None

    def __post_init__(self):
        self.base_url = (self.base_url or os.environ.get("X402_FACILITATOR_URL") or DEFAULT_FACILITATOR_URL).rstrip("/")
        self._fee_payers: dict[str, str] = {}

    def _client(self) -> httpx.Client:
        if self.http is None:
            self.http = httpx.Client(timeout=self.timeout)
        return self.http

    def supported(self) -> dict:
        response = self._client().get(f"{self.base_url}/supported")
        response.raise_for_status()
        return response.json()

    def fee_payer(self, network: str = NETWORK) -> str:
        if network not in self._fee_payers:
            for kind in self.supported().get("kinds", []):
                if (kind.get("x402Version"), kind.get("scheme"), kind.get("network")) == (X402_VERSION, SCHEME, network):
                    fee_payer = (kind.get("extra") or {}).get("feePayer")
                    if fee_payer:
                        self._fee_payers[network] = fee_payer
                        break
            else:
                raise X402Error("unsupported_network", f"facilitator does not support {SCHEME} on {network}")
        return self._fee_payers[network]

    def _post(self, path: str, payload: dict, requirements: dict) -> dict:
        body = {"x402Version": X402_VERSION, "paymentPayload": payload, "paymentRequirements": requirements}
        response = self._client().post(f"{self.base_url}/{path}", json=body)
        try:
            data = response.json()
        except ValueError:
            data = {}
        if response.status_code >= 500 or not isinstance(data, dict) or not data:
            raise X402Error("facilitator_unavailable", f"facilitator /{path} returned HTTP {response.status_code}")
        return data

    def verify(self, payload: dict, requirements: dict) -> dict:
        return self._post("verify", payload, requirements)

    def settle(self, payload: dict, requirements: dict) -> dict:
        return self._post("settle", payload, requirements)


def accepted_matches(accepted: Any, requirements: dict) -> bool:
    """The client must have accepted exactly what we offered (amount, asset, payee, network, fee payer)."""
    if not isinstance(accepted, dict):
        return False
    keys = ("scheme", "network", "amount", "asset", "payTo")
    return (all(str(accepted.get(k)) == str(requirements[k]) for k in keys)
            and (accepted.get("extra") or {}).get("feePayer") == requirements["extra"]["feePayer"])

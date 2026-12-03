"""Seller side: x402-gated quote route.

``require_x402_payment(price_usdc, pay_to)`` is a FastAPI dependency. Unpaid
requests get HTTP 402 with a ``PAYMENT-REQUIRED`` header; paid requests are
checked against what we offered and verified by the facilitator. Settlement
happens only after the quote provider succeeded (``X402Payment.settle``), so a
buyer whose request fails is never charged: its signed transfer just expires.
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

from fastapi import APIRouter, Body, Depends, HTTPException, Request
from fastapi.responses import JSONResponse

from marketplace.x402.protocol import (HEADER_REQUIRED, HEADER_RESPONSE, HEADER_SIGNATURE, LEGACY_HEADER_SIGNATURE,
                                       NETWORK, QUOTE_FEE_USDC, Facilitator, HttpFacilitator, X402Error,
                                       accepted_matches, decode_header, encode_header, hashscan_tx_url,
                                       payment_required, payment_requirements)

log = logging.getLogger(__name__)

QuoteProvider = Callable[[str, dict], dict]
PayTo = str | Callable[[Request], str]

# seller_id -> env var holding its Hedera account ID (payTo). Account IDs, not EVM
# aliases: the Hedera exact scheme pays to 0.0.N and aliases could auto-create accounts.
SELLER_ACCOUNT_ENV: Mapping[str, str] = {"crumbs": "HEDERA_CAKESHOP_ID"}


@dataclass
class X402Payment:
    payload: dict
    requirements: dict
    verification: dict
    facilitator: Facilitator = field(repr=False)
    settlement: dict | None = None

    def settle(self) -> dict:
        if self.settlement is None:
            result = self.facilitator.settle(self.payload, self.requirements)
            if not result.get("success"):
                raise HTTPException(402, detail={"error": "settlement_failed", "reason": result.get("errorReason")},
                                    headers={HEADER_RESPONSE: encode_header(result)})
            self.settlement = result
        return self.settlement

    @property
    def transaction_id(self) -> str | None:
        if not self.settlement:
            return None
        return self.settlement.get("transaction") or self.settlement.get("transactionId")

    def response_headers(self) -> dict[str, str]:
        return {HEADER_RESPONSE: encode_header(self.settlement)} if self.settlement else {}


def require_x402_payment(price_usdc: str | int | float, pay_to: PayTo, *, facilitator: Facilitator | None = None,
                         description: str = "Paid seller quote", network: str = NETWORK) -> Callable[..., X402Payment]:
    """Build a dependency that demands ``price_usdc`` USDC paid to ``pay_to`` (account ID or resolver)."""
    shared = facilitator

    def dependency(request: Request) -> X402Payment:
        nonlocal shared
        shared = shared or HttpFacilitator()
        payee = pay_to(request) if callable(pay_to) else pay_to
        try:
            requirements = payment_requirements(price_usdc, payee, shared.fee_payer(network), network=network)
        except X402Error as exc:
            raise HTTPException(503, detail={"error": exc.reason}) from exc
        except Exception as exc:  # facilitator unreachable: never serve unpaid
            log.warning("x402 facilitator unavailable: %s", type(exc).__name__)
            raise HTTPException(503, detail={"error": "facilitator_unavailable"}) from exc

        def challenge(error: str, status: int = 402):
            body = payment_required(requirements, str(request.url), description, error)
            return HTTPException(status, detail=body, headers={HEADER_REQUIRED: encode_header(body)})

        header = request.headers.get(HEADER_SIGNATURE) or request.headers.get(LEGACY_HEADER_SIGNATURE)
        if not header:
            raise challenge(f"{HEADER_SIGNATURE} header is required")
        try:
            payload = decode_header(header)
        except X402Error as exc:
            raise challenge(exc.reason, 400) from exc
        transaction = (payload.get("payload") or {}).get("transaction")
        if payload.get("x402Version") != 2 or not isinstance(transaction, str) or not transaction:
            raise challenge("invalid_payload", 400)
        if not accepted_matches(payload.get("accepted"), requirements):
            raise challenge("payment_requirements_mismatch")
        try:
            verification = shared.verify(payload, requirements)
        except X402Error as exc:
            raise HTTPException(503, detail={"error": exc.reason}) from exc
        if not verification.get("isValid"):
            raise challenge(str(verification.get("invalidReason") or "payment_invalid"))
        return X402Payment(payload, requirements, verification, shared)

    return dependency


def env_seller_account(seller_id: str) -> str | None:
    var = SELLER_ACCOUNT_ENV.get(seller_id)
    if not var:
        return None
    return os.environ.get(var, "").strip() or None


def unconfigured_quote_provider(seller_id: str, request: dict) -> dict:
    """Default until the real seller agents are wired in; refusing means no settlement (no charge)."""
    raise LookupError(f"No quote provider configured for seller {seller_id!r}")


def create_x402_router(quote_provider: QuoteProvider = unconfigured_quote_provider, *,
                       seller_account: Callable[[str], str | None] = env_seller_account,
                       facilitator: Facilitator | None = None, price_usdc: str = QUOTE_FEE_USDC) -> APIRouter:
    """``POST /x402/sellers/{seller_id}/quote`` behind a ``price_usdc`` x402 fee paid to the seller."""
    router = APIRouter(tags=["x402"])

    def seller_pay_to(request: Request) -> str:
        account = seller_account(request.path_params["seller_id"])
        if not account:  # unknown seller: 404 before any payment is asked for
            raise HTTPException(404, detail={"error": "unknown_seller"})
        return account

    paid = require_x402_payment(price_usdc, seller_pay_to, facilitator=facilitator,
                                description=f"Seller quote ({price_usdc} USDC x402 fee)")

    @router.post("/x402/sellers/{seller_id}/quote")
    def quote(seller_id: str, body: dict[str, Any] = Body(default_factory=dict),
              payment: X402Payment = Depends(paid)):
        try:
            result = quote_provider(seller_id, body)
        except LookupError as exc:
            return JSONResponse(status_code=503, content={"detail": {"error": "quote_unavailable", "message": str(exc)}})
        except ValueError as exc:
            return JSONResponse(status_code=422, content={"detail": {"error": "invalid_quote_request", "message": str(exc)}})
        settlement = payment.settle()
        tx_id = payment.transaction_id
        content = {"seller_id": seller_id, "quote": result,
                   "payment": {"network": settlement.get("network", NETWORK), "transaction_id": tx_id,
                               "amount": payment.requirements["amount"], "asset": payment.requirements["asset"],
                               "pay_to": payment.requirements["payTo"], "payer": payment.verification.get("payer"),
                               "hashscan": hashscan_tx_url(tx_id) if tx_id else None}}
        return JSONResponse(content=content, headers=payment.response_headers())

    return router

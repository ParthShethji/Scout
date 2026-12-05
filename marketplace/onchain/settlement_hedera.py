"""``HederaEscrowSettlement``: the ``Settlement`` protocol on the official AuthCaptureEscrow.

Deal states -> escrow calls (build-plan §2b):
  hold     AGREED -> HELD      payer preApprove + operator authorize (PreApprovalPaymentCollector)
  release  CONFIRMED -> RELEASED   operator capture to the receiver (cake shop payout)
  refund   before authorizationExpiry: operator void; after it: payer reclaim (timeout refund)
  DISPUTED keeps the authorization held; resolve(release|refund) maps to capture|void/reclaim.

Idempotent by deal ID: ``PaymentInfo`` is derived only from the deal (salt = hash(deal_id),
expiries from ``delivery_deadline``), so a retry rebuilds the same payment hash and the
on-chain ``paymentState`` tells whether the step already happened -- even if the DB
transaction that recorded it rolled back. Nothing is charged twice.

INR -> USDC is explicit: usdc = inr / SCOUT_INR_PER_USDC * SCOUT_USDC_DEMO_SCALE, rounded
down to 6 decimals and capped per payment. Both amounts are stored on every record.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_DOWN, Decimal

from marketplace.db import dumps, event, loads
from marketplace.onchain.escrow_client import EscrowClient, EscrowRevert, PaymentInfo, build_payment_info
from marketplace.onchain.escrow_config import (
    HASHSCAN, USDC_DECIMALS, USDC_EVM_ADDRESS, USDC_TOKEN_ID, ConfigError, HederaAccount,
    account_from_env, load_dotenv_if_present,
)

ONE_USDC = 10**USDC_DECIMALS
STATUS = {"hold": "HELD", "release": "RELEASED", "refund": "REFUNDED"}
CAP_REFUSED_KIND = "policy.cap_refused"  # public: amounts in USDC units and the reverted tx hash


class SettlementConflict(RuntimeError):
    """The on-chain escrow state does not allow the requested step."""


@dataclass(frozen=True)
class UsdcConversion:
    inr_per_usdc: Decimal
    demo_scale: Decimal = Decimal(1)
    max_units: int = ONE_USDC  # per-payment safety cap (testnet budget)

    def __post_init__(self):
        if self.inr_per_usdc <= 0 or self.demo_scale <= 0 or self.max_units <= 0:
            raise ConfigError("INR/USDC rate, demo scale and cap must be positive")

    @classmethod
    def from_env(cls, env=os.environ) -> "UsdcConversion":
        rate = env.get("SCOUT_INR_PER_USDC", "").strip()
        if not rate:
            raise ConfigError("SCOUT_INR_PER_USDC must be set for Hedera settlement (no hidden default)")
        return cls(Decimal(rate), Decimal(env.get("SCOUT_USDC_DEMO_SCALE", "1")),
                   int(Decimal(env.get("SCOUT_SETTLEMENT_MAX_USDC", "1")) * ONE_USDC))

    def convert(self, amount_paise: int, currency: str = "INR") -> dict:
        if currency != "INR":
            raise ValueError(f"Hedera settlement converts INR deals only, got {currency!r}")
        inr = Decimal(int(amount_paise)) / 100
        usdc = (inr / self.inr_per_usdc * self.demo_scale).quantize(Decimal(1).scaleb(-USDC_DECIMALS),
                                                                       rounding=ROUND_DOWN)
        units = int(usdc * ONE_USDC)
        if units <= 0:
            raise ValueError("Converted USDC amount rounds to zero")
        if units > self.max_units:
            raise ValueError(f"Converted amount {usdc} USDC exceeds the per-payment cap "
                             f"{Decimal(self.max_units) / ONE_USDC} USDC")
        return {"inr_paise": int(amount_paise), "inr": f"{inr:.2f}", "inr_per_usdc": str(self.inr_per_usdc),
                "demo_scale": str(self.demo_scale), "usdc": f"{usdc:.6f}", "usdc_units": units,
                "token_id": USDC_TOKEN_ID, "rounding": "down to 1e-6 USDC",
                "formula": "usdc = inr / inr_per_usdc * demo_scale"}


def _ts(value: str) -> int:
    return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())


def _tx(res: dict) -> dict:
    return {**res, "hashscan": f"{HASHSCAN}/transaction/{res['txHash']}"}


def recorded_status(c, deal_id) -> str:
    done = {r["operation"] for r in c.all("SELECT operation FROM settlement_operations WHERE deal_id=?", (deal_id,))}
    return "REFUNDED" if "refund" in done else "RELEASED" if "release" in done else "HELD" if "hold" in done else "NONE"


class HederaEscrowSettlement:
    """Hedera testnet escrow settlement. USDC only: one escrow operator per token (Day-1 rule)."""

    adapter = "HederaEscrow"

    def __init__(self, client: EscrowClient, operator: HederaAccount, payer: HederaAccount, receiver: str,
                 conversion: UsdcConversion, auth_grace_s: int = 86400, refund_window_s: int = 7 * 86400,
                 cap_probe: bool = False):
        """``cap_probe``: before each hold, mine one authorize above the approved maximum so the escrow's
        own ``ExceedsMaxAmount`` revert is on-chain evidence that the approval cap holds (gas only)."""
        if auth_grace_s < 0 or refund_window_s < 0:
            raise ConfigError("Escrow windows cannot be negative")
        self.client, self.operator, self.payer, self.receiver = client, operator, payer, receiver
        self.conversion, self.auth_grace_s, self.refund_window_s = conversion, auth_grace_s, refund_window_s
        self.cap_probe = cap_probe

    @classmethod
    def from_env(cls, env=os.environ) -> "HederaEscrowSettlement":
        load_dotenv_if_present()
        shop = env.get("HEDERA_CAKESHOP_EVM_ADDRESS", "").strip() or account_from_env("HEDERA_CAKESHOP").evm_address
        return cls(EscrowClient(), account_from_env("HEDERA_ESCROW_OPERATOR"), account_from_env("HEDERA_BUYER_AGENT"),
                   shop, UsdcConversion.from_env(env), int(env.get("SCOUT_ESCROW_AUTH_GRACE_SECONDS", "86400")),
                   int(env.get("SCOUT_ESCROW_REFUND_WINDOW_SECONDS", str(7 * 86400))),
                   cap_probe=env.get("SCOUT_ESCROW_CAP_PROBE") == "1")

    # ---- deterministic payment --------------------------------------
    def payment_info(self, deal: dict) -> tuple[PaymentInfo, dict]:
        conv = self.conversion.convert(deal["amount"], deal.get("currency", "INR"))
        auth_expiry = _ts(deal["delivery_deadline"]) + self.auth_grace_s
        info = build_payment_info(operator=self.operator.evm_address, payer=self.payer.evm_address,
                                  receiver=self.receiver, max_amount=conv["usdc_units"], deal_id=deal["deal_id"],
                                  now=auth_expiry, pre_approval_ttl=0, authorization_ttl=0,
                                  refund_ttl=self.refund_window_s, token=USDC_EVM_ADDRESS)
        return info, conv

    def chain_status(self, deal: dict) -> dict:
        info, _ = self.payment_info(deal)
        return self.client.payment_state(info)

    # ---- Settlement protocol ----------------------------------------
    def status(self, c, deal_id):
        return recorded_status(c, deal_id)

    def hold(self, c, deal, now): return self._apply(c, deal, "hold", now)
    def release(self, c, deal, now): return self._apply(c, deal, "release", now)
    def refund(self, c, deal, now): return self._apply(c, deal, "refund", now)

    def refund_after_capture(self, c, deal, now):
        raise NotImplementedError(
            "Post-capture dispute refunds need AuthCaptureEscrow.refund with a refund collector "
            "(e.g. OperatorRefundCollector) funded by the operator or receiver; none is deployed on "
            "Hedera testnet yet. Disputes before release keep funds held and refund via void/reclaim.")

    def _apply(self, c, deal, operation, now):
        existing = c.one("SELECT * FROM settlement_operations WHERE deal_id=? AND operation=?",
                         (deal["deal_id"], operation))
        if existing:
            if existing["amount"] != deal["amount"]:
                raise ValueError("Idempotency conflict")
            return loads(existing["result"])
        state = recorded_status(c, deal["deal_id"])
        if (operation == "hold" and state != "NONE") or (operation != "hold" and state != "HELD"):
            raise ValueError("Conflicting settlement operation")
        info, conv = self.payment_info(deal)
        chain = getattr(self, "_chain_" + operation)(info, conv["usdc_units"])
        payment_hash = self.client.payment_hash(info)
        result = {
            "deal_id": deal["deal_id"], "status": STATUS[operation], "amount": deal["amount"],
            "currency": deal["currency"], "rail": deal["rail"], "adapter": self.adapter,
            # Real on-chain settlement (testnet USDC), not a mocked payment.
            "test_mode": False, "network": "hedera-testnet", "chain_id": 296, "conversion": conv,
            "usdc_units": conv["usdc_units"],
            "payment": {"hash": "0x" + bytes(payment_hash).hex(), "salt": hex(info.salt),
                        "operator": info.operator, "payer": info.payer, "receiver": info.receiver,
                        "token": info.token, "maxAmount": info.maxAmount,
                        "authorizationExpiry": info.authorizationExpiry, "refundExpiry": info.refundExpiry,
                        "escrow": self.client.escrow.address},
            **chain,
        }
        for tx in chain["txs"]:  # flat <function>_tx keys so the HCS audit message can carry each hash
            result[f"{tx['function'].lower()}_tx"] = tx["txHash"]
        c.execute("INSERT INTO settlement_operations VALUES (?,?,?,?,?)",
                  (deal["deal_id"], operation, deal["amount"], dumps(result), now.isoformat()))
        if chain.get("cap_probe"):
            event(c, deal["deal_id"], CAP_REFUSED_KIND, {"deal_id": deal["deal_id"], **chain["cap_probe"]}, now)
        event(c, deal["deal_id"], "settlement." + operation, result, now)
        return result

    # ---- chain steps: each first reads paymentState so retries are no-ops ----
    def _chain_hold(self, info: PaymentInfo, units: int) -> dict:
        state = self.client.payment_state(info)
        if state["capturableAmount"] == units:
            return {"method": "authorize", "already_on_chain": True, "txs": [], "onchain_state": state}
        if state["hasCollectedPayment"]:
            raise SettlementConflict(f"Payment for this deal was already collected and settled: {state}")
        txs = []
        if not self.client.is_pre_approved(info):
            txs.append(_tx(self.client.pre_approve(self.payer, info)))
        probe = self._probe_over_cap(info, units) if self.cap_probe else None
        txs.append(_tx(self.client.authorize(self.operator, info, units)))
        state = self.client.payment_state(info)
        if state["capturableAmount"] != units:
            raise SettlementConflict(f"Authorize did not hold the expected amount: {state}")
        out = {"method": "authorize", "already_on_chain": False, "txs": txs, "onchain_state": state}
        if probe:
            out["cap_probe"] = probe
        return out

    def _probe_over_cap(self, info: PaymentInfo, units: int) -> dict | None:
        """Mine an authorize 10% above the approved maximum; the escrow must revert it before any token
        moves. Best effort: a probe that cannot be sent never blocks the real hold."""
        over = units + max(1, units // 10)
        try:
            self.client.authorize(self.operator, info, over, simulate=False, gas=400_000)
        except EscrowRevert as exc:
            if not exc.tx_hash:
                return None
            return {"attempted_usdc_units": over, "max_usdc_units": units, "reason": "ExceedsMaxAmount",
                    "revert_tx": exc.tx_hash, "hashscan": f"{HASHSCAN}/transaction/{exc.tx_hash}"}
        except Exception:
            return None
        raise SettlementConflict("Escrow accepted an authorize above the approved maximum")

    def _chain_release(self, info: PaymentInfo, units: int) -> dict:
        state = self.client.payment_state(info)
        if state["capturableAmount"] == 0 and state["refundableAmount"] == units:
            return {"method": "capture", "already_on_chain": True, "txs": [], "onchain_state": state}
        if state["capturableAmount"] != units:
            raise SettlementConflict(f"Nothing held to capture for this deal: {state}")
        txs = [_tx(self.client.capture(self.operator, info, units))]
        return {"method": "capture", "already_on_chain": False, "txs": txs,
                "onchain_state": self.client.payment_state(info)}

    def _chain_refund(self, info: PaymentInfo, units: int) -> dict:
        state = self.client.payment_state(info)
        if state["hasCollectedPayment"] and state["capturableAmount"] == 0 and state["refundableAmount"] == 0:
            return {"method": "void_or_reclaim", "already_on_chain": True, "txs": [], "onchain_state": state}
        if state["refundableAmount"] > 0:
            raise SettlementConflict("Payment was already captured; post-capture refunds are not supported yet")
        if state["capturableAmount"] != units:
            raise SettlementConflict(f"Nothing held to refund for this deal: {state}")
        if self.client.chain_timestamp() >= info.authorizationExpiry:
            method, res = "reclaim", self.client.reclaim(self.payer, info)  # timeout refund by the payer
        else:
            method, res = "void", self.client.void(self.operator, info)
        return {"method": method, "already_on_chain": False, "txs": [_tx(res)],
                "onchain_state": self.client.payment_state(info)}


class RailSettlement:
    """Routes deals on ``rails`` (default: crypto) to the on-chain escrow, others to ``fallback``."""

    def __init__(self, crypto, fallback, rails=("crypto",)):
        self.crypto, self.fallback, self.rails = crypto, fallback, frozenset(rails)

    def _for(self, deal):
        return self.crypto if deal["rail"] in self.rails else self.fallback

    def status(self, c, deal_id): return recorded_status(c, deal_id)
    def hold(self, c, deal, now): return self._for(deal).hold(c, deal, now)
    def release(self, c, deal, now): return self._for(deal).release(c, deal, now)
    def refund(self, c, deal, now): return self._for(deal).refund(c, deal, now)

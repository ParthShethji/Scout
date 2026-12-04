"""Day-4 on-chain safety cases, run through the real deal service (``Marketplace``) on escrow.

Each case agrees a ₹2,050 Crumbs & Co. cake deal (menu quote, no x402 fee) in the given isolated
database and settles it with the given ``HederaEscrowSettlement``:

  dispute   hold -> dispute -> on-chain capturableAmount still == amount, shop unpaid -> resolve(refund) = void
  timeout   hold with a short authorizationExpiry -> capture after expiry reverts -> expire() = payer reclaim
  release   hold -> confirm (capture to the cake shop) -> buyer agent 205 rates agent 206 on ERC-8004
  revoked   allowance set to 0 mid-negotiation -> hold fails, mined authorize reverts -> re-grant

Dependencies are injected so the same code runs against testnet (scripts/demo/safety_e2e.py) and
against fakes (checks/test_d4_safety.py). Only public data is recorded: tx hashes, token balances
of our own demo accounts and escrow store, deal IDs, public prices.
"""
from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from marketplace.models import NeedInput
from marketplace.onboarding import DEMO_BUYER_ID
from marketplace.onchain.escrow_client import EscrowRevert
from marketplace.onchain.escrow_config import HASHSCAN, USDC_EVM_ADDRESS
from marketplace.sellers.seed import CAKE_CATEGORY
from marketplace.service import Marketplace

IST = timezone(timedelta(hours=5, minutes=30))
CAKE_PAISE = 205000
CRUMBS_AGENT_ID = 206
MINED_REVERT_GAS = 400_000


def link(tx_hash: str | None) -> str | None:
    return f"{HASHSCAN}/transaction/{tx_hash}" if tx_hash else None


class SafetyCases:
    """Runs the cases; ``evidence`` collects tx hashes, links and balances per case."""

    def __init__(self, db, settlement, *, allowance, verifier=None, give_feedback: Callable | None = None,
                 reputation_summary: Callable | None = None, now: Callable[[], datetime] | None = None,
                 sleep: Callable[[float], None] = time.sleep, log: Callable[[str], None] = print,
                 timeout_window_s: int = 150):
        self.db, self.s, self.client = db, settlement, settlement.client
        self.allowance, self.verifier = allowance, verifier
        self.give_feedback, self.reputation_summary = give_feedback, reputation_summary
        self.now = now or (lambda: datetime.now(timezone.utc))
        self.sleep, self.log, self.timeout_window_s = sleep, log, timeout_window_s
        self.evidence: dict[str, Any] = {}
        self.open_holds: list = []  # PaymentInfo of every hold, voided by cleanup() if still capturable

    # ---- reads -------------------------------------------------------
    def balances(self) -> dict:
        bal = lambda who: self.client.token_balance(USDC_EVM_ADDRESS, who)  # noqa: E731
        return {"buyer": bal(self.s.payer.evm_address), "shop": bal(self.s.receiver),
                "store": bal(self.client.token_store(self.s.operator.evm_address))}

    def _tx(self, res: dict, label: str | None = None) -> dict:
        out = {"function": label or res.get("function"), "txHash": res["txHash"], "hashscan": link(res["txHash"])}
        if "status" in res:
            out["status"] = res["status"]
        self.log(f"  {out['function']}: {out['hashscan']}")
        return out

    # ---- deal setup ---------------------------------------------------
    def _market(self):
        offset = [timedelta(0)]
        market = Marketplace(self.db, clock=lambda: self.now() + offset[0], settlement=self.s,
                             seller_verifier=self.verifier)
        return market, offset

    def _negotiated(self, market, offset) -> str:
        """need -> discovery -> RFQ -> menu quote ₹2,400 -> 3 turns. Returns the thread ID."""
        delivery = (market.clock().astimezone(IST) + timedelta(days=2)).date().isoformat()
        attrs = {"guests": "15", "message": "Happy Birthday", "delivery_date": delivery,
                 "delivery_window": "16:00-18:00"}
        need_id = market.create_need(NeedInput(
            buyer_id=DEMO_BUYER_ID, text="Custom birthday cake for the party", city="Bengaluru",
            category_path=CAKE_CATEGORY, attributes=attrs, local_only=True,
            hard_attributes={"eggless": "true", "flavour": "chocolate"},
            limits=dict(max_amount=300000, allowed_rails=["crypto"],
                        expires_at=market.clock() + timedelta(days=3))))["need_id"]
        found = market.discovery(need_id)
        if [r["listing_id"] for r in found["rfq_candidates"]] != ["crumbs-chocolate"]:
            raise AssertionError(f"expected only Crumbs & Co. to pass discovery: {found['rfq_candidates']}")
        rfq = market.start_rfq(need_id, deadline_seconds=10, min_quotes=1)
        market.mock_quotes(rfq["rfq_id"]); offset[0] += timedelta(seconds=11)
        market.unseal(rfq["rfq_id"])
        thread_id = market.threads(rfq["rfq_id"])[0]["thread_id"]
        for _ in range(3):
            offset[0] += timedelta(seconds=1); market.negotiate(thread_id)
        return thread_id

    def _agreed(self, market, offset, during_negotiation: Callable | None = None) -> str:
        thread_id = self._negotiated(market, offset)
        if during_negotiation:
            during_negotiation(market, thread_id)
        deal_id = market.accept(thread_id)["deal_id"]
        if market.deal(deal_id)["amount"] != CAKE_PAISE:
            raise AssertionError(f"unexpected deal amount {market.deal(deal_id)['amount']}")
        return deal_id

    def _hold(self, market, deal_id) -> tuple[Any, int, list]:
        res = market.hold(deal_id, human_approved=True)
        info, conv = self.s.payment_info(market.deal(deal_id))
        self.open_holds.append(info)
        return info, conv["usdc_units"], [self._tx(t) for t in res.get("txs", [])]

    # ---- cases --------------------------------------------------------
    def allowance_topup(self, units: int) -> dict:
        self.log("case 1: allowance top-up")
        before = self.allowance.read()
        tx = self.allowance.set(units)
        after = self.allowance.wait_for(units)
        ev = {"ok": after == units, "allowance_before_units": before, "allowance_after_units": after,
              "tx": tx, "moves_money": False}
        self.evidence["1_allowance_topup"] = ev
        return ev

    def dispute(self) -> dict:
        self.log("case 2: dispute keeps the money held")
        market, offset = self._market()
        deal_id = self._agreed(market, offset)
        before = self.balances()
        info, units, txs = self._hold(market, deal_id)
        held = self.balances()
        market.dispute(deal_id)
        state = self.client.payment_state(info)
        during = self.balances()
        disputed = market.deal(deal_id)
        checks = {
            "deal_disputed": disputed["state"] == "DISPUTED" and disputed["settlement_status"] == "HELD",
            "capturable_equals_amount": state["capturableAmount"] == units,
            "shop_got_nothing": during["shop"] == before["shop"],
            "store_holds_amount": during["store"] - before["store"] == units,
        }
        refund = market.resolve(deal_id, "refund")
        txs += [self._tx(t) for t in refund["txs"]]
        after = self.balances()
        final = self.client.payment_state(info)
        checks.update(refund_was_void=refund["method"] == "void",
                      buyer_refunded=after["buyer"] == before["buyer"],
                      store_released=after["store"] == before["store"],
                      nothing_capturable=final["capturableAmount"] == 0 and final["refundableAmount"] == 0)
        ev = {"ok": all(checks.values()), "checks": checks, "deal_id": deal_id, "usdc_units": units,
              "onchain_state_while_disputed": state, "onchain_state_after": final, "txs": txs,
              "balances": {"before": before, "held": held, "disputed": during, "after": after}}
        self.evidence["2_dispute_held_then_void"] = ev
        return ev

    def timeout(self) -> dict:
        self.log(f"case 3: authorizationExpiry ~{self.timeout_window_s}s ahead, never captured -> reclaim")
        market, offset = self._market()
        thread_id = self._negotiated(market, offset)
        days = self._offer_days(thread_id)
        # The deal's delivery deadline (= authorizationExpiry with zero grace) is clock + delivery_days at
        # accept. Shift the service clock so the deadline lands timeout_window_s from now (real time).
        offset[0] = -timedelta(days=days) + timedelta(seconds=self.timeout_window_s)
        grace = self.s.auth_grace_s
        self.s.auth_grace_s = 0
        try:
            deal_id = market.accept(thread_id)["deal_id"]
            before = self.balances()
            info, units, txs = self._hold(market, deal_id)
            held = self.balances()
            early = self._expect_revert(self.client.reclaim, self.s.payer, info)
            self.log(f"  waiting for chain time >= authorizationExpiry {info.authorizationExpiry}")
            while self.client.chain_timestamp() < info.authorizationExpiry + 2:
                self.sleep(5)
            late_capture = self._expect_revert(self.client.capture, self.s.operator, info, units)
            mined_capture = self._expect_mined_revert(self.client.capture, self.s.operator, info, units)
            offset[0] = timedelta(0)  # service clock back to real time: the deal is past its deadline
            expired = market.expire()
            deal = market.deal(deal_id)
            refund = next(e["payload"] for e in deal["events"] if e["kind"] == "settlement.refund")
            txs += [self._tx(t) for t in refund["txs"]]
        finally:
            self.s.auth_grace_s = grace
        after = self.balances()
        final = self.client.payment_state(info)
        checks = {"capture_after_expiry_reverts": "AfterAuthorizationExpiry" in late_capture,
                  "capture_after_expiry_mined_revert": bool(mined_capture),
                  "reclaim_before_expiry_reverts": "BeforeAuthorizationExpiry" in early,
                  "refund_was_reclaim": refund["method"] == "reclaim",
                  "deal_timed_out": deal["state"] == "TIMEOUT" and expired["expired_deals"] >= 1,
                  "buyer_refunded": after["buyer"] == before["buyer"],
                  "shop_got_nothing": after["shop"] == before["shop"],
                  "store_released": after["store"] == before["store"]}
        ev = {"ok": all(checks.values()), "checks": checks, "deal_id": deal_id, "usdc_units": units,
              "authorization_expiry": info.authorizationExpiry, "early_reclaim_revert": early,
              "late_capture_revert": late_capture,
              "late_capture_mined_revert": {"txHash": mined_capture, "hashscan": link(mined_capture)},
              "onchain_state_after": final, "txs": txs,
              "balances": {"before": before, "held": held, "after": after}}
        self.evidence["3_timeout_reclaim"] = ev
        return ev

    def revoked_allowance(self, regrant_units: int) -> dict:
        self.log("case 4: allowance revoked during negotiation -> authorize reverts on chain")
        market, offset = self._market()
        revoke: dict = {}

        def revoke_mid_negotiation(market, thread_id):
            revoke["tx"] = self.allowance.set(0)
            revoke["allowance_units"] = self.allowance.wait_for(0)

        deal_id = self._agreed(market, offset, revoke_mid_negotiation)
        before = self.balances()
        try:
            market.hold(deal_id, human_approved=True)
            hold_error = None
        except EscrowRevert as exc:
            hold_error = str(exc.reason)
        deal = market.deal(deal_id)
        info, conv = self.s.payment_info(deal)
        units = conv["usdc_units"]
        mined = self._expect_mined_revert(self.client.authorize, self.s.operator, info, units)
        state = self.client.payment_state(info)
        after = self.balances()
        regrant = self.allowance.set(regrant_units)
        allowance_after = self.allowance.wait_for(regrant_units)
        checks = {"allowance_was_zero": revoke["allowance_units"] == 0,
                  "service_hold_refused": hold_error is not None,
                  "deal_not_held": deal["state"] == "AGREED" and deal["settlement_status"] == "NONE",
                  "mined_authorize_reverted": bool(mined),
                  "nothing_collected": state["hasCollectedPayment"] is False and state["capturableAmount"] == 0,
                  "no_money_moved": after == before,
                  "allowance_regranted": allowance_after == regrant_units}
        ev = {"ok": all(checks.values()), "checks": checks, "deal_id": deal_id, "usdc_units": units,
              "revoke_tx": revoke["tx"], "service_hold_error": hold_error,
              "mined_authorize_revert": {"txHash": mined, "hashscan": link(mined)},
              "onchain_state": state, "regrant_tx": regrant, "allowance_after_units": allowance_after,
              "balances": {"before": before, "after": after}}
        self.evidence["4_revoked_allowance_blocks_authorize"] = ev
        return ev

    def release_and_feedback(self, score: int = 95) -> dict:
        self.log("case 5: hold -> release (capture) -> ERC-8004 feedback 205 -> 206")
        market, offset = self._market()
        deal_id = self._agreed(market, offset)
        before = self.balances()
        info, units, txs = self._hold(market, deal_id)
        release = market.confirm(deal_id)
        txs += [self._tx(t) for t in release["txs"]]
        after = self.balances()
        deal = market.deal(deal_id)
        rep_before = self.reputation_summary(CRUMBS_AGENT_ID)
        feedback = self.give_feedback(deal, score, seller_agent_id=CRUMBS_AGENT_ID, db=self.db, now=market.clock())
        again = self.give_feedback(deal, score, seller_agent_id=CRUMBS_AGENT_ID, db=self.db, now=market.clock())
        rep_after = self.reputation_summary(CRUMBS_AGENT_ID)
        if feedback.get("tx"):
            self.log(f"  giveFeedback: {feedback['tx']['hashscan']}")
        checks = {"deal_released": deal["state"] == "RELEASED" and release["method"] == "capture",
                  "shop_paid_amount": after["shop"] - before["shop"] == units,
                  "buyer_paid_amount": before["buyer"] - after["buyer"] == units,
                  "capture_within_budget": units <= 250_000,
                  "feedback_given": feedback["status"] == "given",
                  "feedback_idempotent": again["status"] == "already_given"
                  and again.get("feedback_index") == feedback.get("feedback_index"),
                  "reputation_count_increased": rep_after["count"] == rep_before["count"] + 1}
        ev = {"ok": all(checks.values()), "checks": checks, "deal_id": deal_id, "usdc_units": units,
              "txs": txs, "feedback": feedback, "feedback_retry": {"status": again["status"],
                                                                  "source": again.get("source")},
              "reputation_before": rep_before, "reputation_after": rep_after,
              "balances": {"before": before, "after": after}}
        self.evidence["5_release_then_reputation"] = ev
        return ev

    # ---- helpers ------------------------------------------------------
    def _offer_days(self, thread_id) -> int:
        from marketplace.db import loads

        with self.db.tx() as c:
            row = c.one("SELECT current_offer FROM threads WHERE thread_id=?", (thread_id,))
        return int(loads(row["current_offer"])["delivery_days"])

    def _expect_revert(self, fn, *args) -> str:
        try:
            res = fn(*args)
        except EscrowRevert as exc:
            self.log(f"  {exc.function}: reverted as expected ({exc.reason})")
            return exc.reason
        raise AssertionError(f"{getattr(fn, '__name__', fn)} unexpectedly succeeded: {res}")

    def _expect_mined_revert(self, fn, *args) -> str:
        """Send without the eth_call precheck so the failure is a real (status 0) transaction."""
        try:
            res = fn(*args, simulate=False, gas=MINED_REVERT_GAS)
        except EscrowRevert as exc:
            if not exc.tx_hash:
                raise
            self.log(f"  {exc.function} (mined, status 0): {link(exc.tx_hash)}")
            return exc.tx_hash
        raise AssertionError(f"{getattr(fn, '__name__', fn)} unexpectedly succeeded on chain: {res}")

    def cleanup(self) -> list[str]:
        """Void anything still capturable (never leave USDC in escrow); returns void tx hashes."""
        voided = []
        for info in self.open_holds:
            try:
                state = self.client.payment_state(info)
                if state["capturableAmount"]:
                    if self.client.chain_timestamp() >= info.authorizationExpiry:
                        voided.append(self.client.reclaim(self.s.payer, info)["txHash"])
                    else:
                        voided.append(self.client.void(self.s.operator, info)["txHash"])
            except Exception as exc:  # report, keep cleaning the rest
                self.log(f"  cleanup failed for one hold: {type(exc).__name__}: {exc}")
        return voided

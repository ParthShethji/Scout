"""Live Day-1 checks against the deployed escrow on Hedera testnet (build-plan §2b / §4 Day 1).

Scenarios (each with a fresh deal_id-derived salt):
  capture  : preApprove -> authorize -> capture   (HELD -> RELEASED)
  void     : preApprove -> authorize -> void      (HELD -> REFUNDED)
  replay   : authorize again with the capture deal's PaymentInfo -> must revert
  over     : allowance below amount -> authorize must revert
  reclaim  : short authorizationExpiry; reclaim before expiry reverts, after expiry succeeds
Only called by scripts/hedera/escrow_roundtrip.py and opt-in live tests.
"""
from __future__ import annotations

import time
import uuid

from marketplace.onchain.allowance import set_allowance, token_balance
from marketplace.onchain.escrow_client import EscrowClient, EscrowRevert, build_payment_info
from marketplace.onchain.escrow_config import HASHSCAN, HederaAccount


class Day1Checks:
    def __init__(self, client: EscrowClient, operator: HederaAccount, buyer: HederaAccount,
                 shop: HederaAccount, token_id: str, token_evm: str, amount: int, log=print):
        self.c, self.operator, self.buyer, self.shop = client, operator, buyer, shop
        self.token_id, self.token_evm, self.amount, self.log = token_id, token_evm, amount, log
        self.collector_id = client.deployment["contracts"]["PreApprovalPaymentCollector"]["contractId"]
        self.run_id = uuid.uuid4().hex[:8]
        self.results: dict[str, dict] = {}

    # -- helpers -------------------------------------------------------
    def info(self, name: str, **ttl):
        return build_payment_info(operator=self.operator.evm_address, payer=self.buyer.evm_address,
                                  receiver=self.shop.evm_address, max_amount=self.amount,
                                  deal_id=f"w1-day1-{self.run_id}-{name}", token=self.token_evm, **ttl)

    def store_balance(self) -> int:
        return self.c.token_balance(self.token_evm, self.c.token_store(self.operator.evm_address))

    def _tx(self, label: str, res: dict) -> dict:
        self.log(f"  {label}: {res['txHash']} gas={res.get('gasUsed')} {HASHSCAN}/transaction/{res['txHash']}")
        return res

    def _expect_revert(self, label: str, fn, *args) -> str:
        try:
            res = fn(*args)
        except EscrowRevert as exc:
            self.log(f"  {label}: reverted as expected ({exc.reason})")
            return exc.reason
        raise AssertionError(f"{label} unexpectedly succeeded: {res}")

    def _expect_onchain_revert(self, label: str, fn, *args) -> str:
        """Mine the failing call (no simulation) and return its tx hash as evidence."""
        try:
            res = fn(*args, simulate=False, gas=400_000)
        except EscrowRevert as exc:
            self.log(f"  {label} (mined): status 0 {HASHSCAN}/transaction/{exc.tx_hash}")
            return exc.tx_hash
        raise AssertionError(f"{label} unexpectedly succeeded on-chain: {res}")

    def _authorize(self, info) -> list[dict]:
        txs = [self._tx("preApprove", self.c.pre_approve(self.buyer, info))]
        txs.append(self._tx("authorize", self.c.authorize(self.operator, info, self.amount)))
        state = self.c.payment_state(info)
        assert state["capturableAmount"] == self.amount, state
        return txs

    # -- scenarios -----------------------------------------------------
    def capture(self):
        self.log("capture: authorize -> capture")
        info = self.info("capture")
        shop_before = self.c.token_balance(self.token_evm, self.shop.evm_address)
        txs = self._authorize(info)
        held = self.store_balance()
        txs.append(self._tx("capture", self.c.capture(self.operator, info, self.amount)))
        shop_after = self.c.token_balance(self.token_evm, self.shop.evm_address)
        assert shop_after - shop_before == self.amount, (shop_before, shop_after)
        self.results["capture"] = {"ok": True, "tokenStoreHeldAfterAuthorize": held, "txs": txs,
                                   "state": self.c.payment_state(info)}
        return info

    def void(self):
        self.log("void: authorize -> void")
        info = self.info("void")
        buyer_before = self.c.token_balance(self.token_evm, self.buyer.evm_address)
        txs = self._authorize(info)
        txs.append(self._tx("void", self.c.void(self.operator, info)))
        assert self.c.token_balance(self.token_evm, self.buyer.evm_address) == buyer_before
        self.results["void"] = {"ok": True, "txs": txs, "state": self.c.payment_state(info)}

    def replay(self, captured_info):
        self.log("replay: same salt/PaymentInfo authorized twice")
        reason = self._expect_revert("authorize (replay)", self.c.authorize, self.operator, captured_info, self.amount)
        assert "PaymentAlreadyCollected" in reason, reason
        mined = self._expect_onchain_revert("authorize (replay)", self.c.authorize, self.operator, captured_info,
                                            self.amount)
        reason2 = self._expect_revert("preApprove (replay)", self.c.pre_approve, self.buyer, captured_info)
        self.results["replay"] = {"ok": True, "authorizeRevert": reason, "minedRevertTx": mined,
                                  "preApproveRevert": reason2}

    def over_allowance(self):
        self.log("over: allowance below amount")
        info = self.info("over")
        set_allowance(self.buyer, self.collector_id, self.amount // 2, self.token_id)
        time.sleep(2)
        try:
            self._tx("preApprove", self.c.pre_approve(self.buyer, info))
            reason = self._expect_revert("authorize over allowance", self.c.authorize, self.operator, info, self.amount)
            mined = self._expect_onchain_revert("authorize over allowance", self.c.authorize, self.operator, info,
                                                self.amount)
        finally:
            set_allowance(self.buyer, self.collector_id, self.allowance_total, self.token_id)
        assert self.c.payment_state(info)["hasCollectedPayment"] is False
        self.results["over_allowance"] = {"ok": True, "revert": reason, "minedRevertTx": mined,
                                          "allowanceUnits": self.amount // 2}

    def reclaim(self, ttl: int = 25):
        self.log(f"reclaim: authorizationExpiry = now+{ttl}s")
        info = self.info("reclaim", pre_approval_ttl=ttl, authorization_ttl=ttl, refund_ttl=ttl)
        buyer_before = self.c.token_balance(self.token_evm, self.buyer.evm_address)
        txs = self._authorize(info)
        early = self._expect_revert("reclaim before expiry", self.c.reclaim, self.buyer, info)
        assert "BeforeAuthorizationExpiry" in early, early
        while self.c.w3.eth.get_block("latest")["timestamp"] < info.authorizationExpiry + 2:
            time.sleep(3)
        txs.append(self._tx("reclaim", self.c.reclaim(self.buyer, info)))
        assert self.c.token_balance(self.token_evm, self.buyer.evm_address) == buyer_before
        self.results["reclaim"] = {"ok": True, "earlyRevert": early, "txs": txs, "state": self.c.payment_state(info)}

    def run_all(self, allowance_total: int) -> dict:
        self.allowance_total = allowance_total
        set_allowance(self.buyer, self.collector_id, allowance_total, self.token_id)
        time.sleep(2)
        captured = self.capture()
        self.void()
        self.replay(captured)
        self.over_allowance()
        self.reclaim()
        self.results["mirrorBalances"] = {
            "buyer": token_balance(self.buyer.account_id, self.token_id),
            "shop": token_balance(self.shop.account_id, self.token_id),
        }
        return self.results

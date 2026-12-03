"""W1 Day 2 live check of HederaEscrowSettlement on Hedera TESTNET. Opt-in only; spends testnet USDC/HBAR.

  SCOUT_LIVE_HEDERA=1 SCOUT_LIVE_HEDERA_WRITE=settlement pytest -s checks/test_d2_settlement_live.py

Budget: a Rs 2,050 cake at 85 INR/USDC x 0.01 demo scale = 0.241176 USDC per payment.
Default scenarios (SCOUT_LIVE_SETTLEMENT_ONLY=void,reclaim) cost no USDC: a hold is voided, another is
reclaimed by the payer after authorizationExpiry. Add ``capture`` to pay the cake shop 0.241176 USDC.
Nothing is left in escrow (anything still capturable is voided in ``finally``).
"""
from __future__ import annotations

import os
import time
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("SCOUT_LIVE_HEDERA") != "1" or os.environ.get("SCOUT_LIVE_HEDERA_WRITE") != "settlement",
    reason="live paid settlement check: set SCOUT_LIVE_HEDERA=1 SCOUT_LIVE_HEDERA_WRITE=settlement")

CAKE_PAISE = 205000


def test_live_hold_void_capture_reclaim():
    from marketplace.onchain.escrow_config import USDC_EVM_ADDRESS
    from marketplace.onchain.settlement_hedera import HederaEscrowSettlement, UsdcConversion
    conv = UsdcConversion(Decimal("85"), Decimal("0.01"), max_units=1_000_000)
    s = HederaEscrowSettlement.from_env({"SCOUT_INR_PER_USDC": "85"})
    s.conversion = conv
    units = conv.convert(CAKE_PAISE)["usdc_units"]
    assert units <= 1_000_000
    bal = lambda who: s.client.token_balance(USDC_EVM_ADDRESS, who)  # noqa: E731
    store = s.client.token_store(s.operator.evm_address)
    before = {"buyer": bal(s.payer.evm_address), "shop": bal(s.receiver), "store": bal(store)}
    print("balances before", before)
    run = uuid.uuid4().hex[:8]
    now = datetime.now(timezone.utc)

    def deal(name, deadline):
        return {"deal_id": f"d2-live-{run}-{name}", "amount": CAKE_PAISE, "currency": "INR", "rail": "crypto",
                "delivery_deadline": deadline.isoformat()}

    def show(label, res):
        for tx in res["txs"]:
            print(f"  {label}: {tx['function']} {tx['hashscan']} gas={tx.get('gasUsed')}")
        return res

    held = []
    try:
        _scenarios(s, deal, show, bal, before, units, now, held)
    finally:  # never leave USDC in escrow: void anything still capturable
        for info in held:
            if s.client.payment_state(info)["capturableAmount"]:
                print("  cleanup void", s.client.void(s.operator, info)["txHash"])
    after = {"buyer": bal(s.payer.evm_address), "shop": bal(s.receiver), "store": bal(store)}
    print("balances after", after)
    assert after["store"] == before["store"]  # nothing left in escrow


def _scenarios(s, deal, show, bal, before, units, now, held):
    from test_d2_settlement import MemoryConn

    only = {x for x in os.environ.get("SCOUT_LIVE_SETTLEMENT_ONLY", "void,reclaim").split(",") if x}
    c = MemoryConn()
    if "void" in only:
        _void(s, deal, show, bal, before, units, now, held, c)
    if "capture" in only:
        _capture(s, deal, show, units, now, held, c)
    if "reclaim" in only:
        _reclaim(s, deal, show, now, held, c)


def _void(s, deal, show, bal, before, units, now, held, c):
    from test_d2_settlement import MemoryConn

    # 1. hold -> retried hold (no new tx, even with a fresh record store) -> refund = void
    d1 = deal("void", now + timedelta(days=1)); held.append(s.payment_info(d1)[0])
    show("hold", s.hold(c, d1, now))
    assert bal(s.payer.evm_address) == before["buyer"] - units
    retry = s.hold(MemoryConn(), d1, now)
    assert retry["already_on_chain"] is True and retry["txs"] == []
    assert show("refund", s.refund(c, d1, now))["method"] == "void"
    assert bal(s.payer.evm_address) == before["buyer"]


def _capture(s, deal, show, units, now, held, c):
    # 2. hold -> release = capture to the cake shop (the single live capture)
    d2 = deal("capture", now + timedelta(days=1)); held.append(s.payment_info(d2)[0])
    show("hold", s.hold(c, d2, now))
    assert show("release", s.release(c, d2, now))["method"] == "capture"
    assert s.chain_status(d2)["refundableAmount"] == units  # captured; shop balance may move concurrently


def _reclaim(s, deal, show, now, held, c):
    # 3. timeout refund: authorizationExpiry = deadline (grace 0); payer reclaims after it
    s.auth_grace_s = 0
    d3 = deal("reclaim", datetime.now(timezone.utc) + timedelta(seconds=45)); held.append(s.payment_info(d3)[0])
    info, _ = s.payment_info(d3)
    show("hold", s.hold(c, d3, now))
    while s.client.chain_timestamp() < info.authorizationExpiry + 2:
        time.sleep(3)
    assert show("refund", s.refund(c, d3, now))["method"] == "reclaim"


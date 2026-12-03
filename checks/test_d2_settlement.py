"""W1 Day 2 offline tests: HederaEscrowSettlement against an in-memory escrow double. No network."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from eth_utils import keccak

from marketplace.db import loads
from marketplace.onchain.escrow_config import ConfigError, HederaAccount
from marketplace.onchain.settlement_hedera import (
    HederaEscrowSettlement, RailSettlement, SettlementConflict, UsdcConversion,
)
from marketplace.settlement import MockLedger, settlement_from_env

NOW = datetime(2026, 12, 3, 12, tzinfo=timezone.utc)
SHOP = "0x" + "cc" * 20


class MemoryConn:
    """Just enough of marketplace.db.Connection for the settlement adapters."""

    def __init__(self):
        self.ops, self.events = {}, []

    def one(self, q, p):
        return self.ops.get(p)

    def all(self, q, p):
        return [{"operation": op} for (d, op) in self.ops if d == p[0]]

    def execute(self, q, p):
        if q.startswith("INSERT INTO settlement_operations"):
            assert (p[0], p[1]) not in self.ops
            self.ops[(p[0], p[1])] = {"amount": p[2], "result": p[3]}
        elif q.startswith("INSERT INTO events"):
            self.events.append({"kind": p[2], "payload": loads(p[3])})


class FakeEscrow:
    """Mimics AuthCaptureEscrow + PreApprovalPaymentCollector state rules."""

    def __init__(self):
        self.state, self.pre, self.calls, self.now = {}, set(), [], int(NOW.timestamp())
        self.escrow = type("E", (), {"address": "0x93601C8f9dfDF7398daA902a839Fcf4386B6cf77"})()

    def payment_hash(self, info):
        return keccak(repr(info.as_tuple()).encode())

    def payment_state(self, info):
        return dict(self.state.get(self.payment_hash(info), {"hasCollectedPayment": False, "capturableAmount": 0,
                                                             "refundableAmount": 0}))

    def is_pre_approved(self, info):
        return self.payment_hash(info) in self.pre

    def chain_timestamp(self):
        return self.now

    def _tx(self, name, signer):
        self.calls.append((name, signer.account_id))
        return {"function": name, "txHash": "0x%064x" % len(self.calls), "status": 1}

    def pre_approve(self, payer, info):
        assert payer.evm_address == info.payer and not self.is_pre_approved(info)
        self.pre.add(self.payment_hash(info))
        return self._tx("preApprove", payer)

    def authorize(self, operator, info, amount):
        h = self.payment_hash(info)
        assert operator.evm_address == info.operator and h in self.pre and amount <= info.maxAmount
        assert h not in self.state and self.now < info.preApprovalExpiry
        self.state[h] = {"hasCollectedPayment": True, "capturableAmount": amount, "refundableAmount": 0}
        return self._tx("authorize", operator)

    def capture(self, operator, info, amount):
        s = self.state[self.payment_hash(info)]
        assert self.now < info.authorizationExpiry and s["capturableAmount"] >= amount
        s.update(capturableAmount=s["capturableAmount"] - amount, refundableAmount=s["refundableAmount"] + amount)
        return self._tx("capture", operator)

    def void(self, operator, info):
        s = self.state[self.payment_hash(info)]
        assert s["capturableAmount"] > 0
        s["capturableAmount"] = 0
        return self._tx("void", operator)

    def reclaim(self, payer, info):
        s = self.state[self.payment_hash(info)]
        assert payer.evm_address == info.payer and self.now >= info.authorizationExpiry and s["capturableAmount"]
        s["capturableAmount"] = 0
        return self._tx("reclaim", payer)


def account(n, acct):
    return HederaAccount(acct, "0x" + f"{n:02x}" * 32)


@pytest.fixture
def setup():
    chain = FakeEscrow()
    conv = UsdcConversion(Decimal("85"), Decimal("0.01"))
    s = HederaEscrowSettlement(chain, account(1, "0.0.11711268"), account(2, "0.0.11711200"), SHOP, conv)
    return s, chain, MemoryConn()


def deal(deal_id="deal-1", amount=205000, deadline=NOW + timedelta(days=2), rail="crypto"):
    return {"deal_id": deal_id, "amount": amount, "currency": "INR", "rail": rail,
            "delivery_deadline": deadline.isoformat()}


def test_conversion_is_explicit_rounded_down_and_capped():
    conv = UsdcConversion(Decimal("85"), Decimal("0.01"))
    out = conv.convert(205000)  # Rs 2,050.00
    assert out["inr"] == "2050.00" and out["usdc"] == "0.241176" and out["usdc_units"] == 241176
    assert out["inr_per_usdc"] == "85" and out["demo_scale"] == "0.01"
    with pytest.raises(ValueError, match="cap"):
        UsdcConversion(Decimal("85")).convert(205000)  # 24.1 USDC > 1 USDC cap
    with pytest.raises(ValueError, match="zero"):
        UsdcConversion(Decimal("85"), Decimal("0.001")).convert(1)
    with pytest.raises(ValueError, match="INR"):
        conv.convert(100, "USD")
    with pytest.raises(ConfigError, match="SCOUT_INR_PER_USDC"):
        UsdcConversion.from_env({})
    env = UsdcConversion.from_env({"SCOUT_INR_PER_USDC": "84.5", "SCOUT_USDC_DEMO_SCALE": "0.001",
                                   "SCOUT_SETTLEMENT_MAX_USDC": "0.5"})
    assert env.max_units == 500_000 and env.demo_scale == Decimal("0.001")


def test_payment_info_is_deterministic_per_deal(setup):
    s, _, _ = setup
    a, _ = s.payment_info(deal())
    b, _ = s.payment_info(deal())
    c, _ = s.payment_info(deal("deal-2"))
    assert a == b and a.salt != c.salt
    assert a.receiver == SHOP and a.maxAmount == 241176
    assert a.preApprovalExpiry == a.authorizationExpiry == int((NOW + timedelta(days=3)).timestamp())
    assert a.refundExpiry == a.authorizationExpiry + 7 * 86400


def test_hold_release_records_both_amounts_and_hashscan(setup):
    s, chain, c = setup
    held = s.hold(c, deal(), NOW)
    assert held["status"] == "HELD" and held["method"] == "authorize"
    assert [t["function"] for t in held["txs"]] == ["preApprove", "authorize"]
    assert held["txs"][0]["hashscan"].startswith("https://hashscan.io/testnet/transaction/0x")
    assert held["amount"] == 205000 and held["conversion"]["usdc_units"] == 241176
    assert s.status(c, "deal-1") == "HELD"
    released = s.release(c, deal(), NOW)
    assert released["method"] == "capture" and released["onchain_state"]["refundableAmount"] == 241176
    assert s.status(c, "deal-1") == "RELEASED"
    assert [e["kind"] for e in c.events] == ["settlement.hold", "settlement.release"]
    assert [n for n, _ in chain.calls] == ["preApprove", "authorize", "capture"]


def test_retried_hold_never_charges_twice(setup):
    s, chain, c = setup
    first = s.hold(c, deal(), NOW)
    assert s.hold(c, deal(), NOW) == first  # recorded: no chain call
    # DB transaction rolled back after the chain call: a fresh store re-detects the authorization.
    again = s.hold(MemoryConn(), deal(), NOW)
    assert again["already_on_chain"] is True and again["txs"] == []
    assert [n for n, _ in chain.calls] == ["preApprove", "authorize"]
    with pytest.raises(ValueError, match="Idempotency"):
        s.hold(c, deal(amount=205100), NOW)


def test_refund_before_expiry_voids_and_after_expiry_reclaims(setup):
    s, chain, c = setup
    s.hold(c, deal(), NOW)
    assert s.refund(c, deal(), NOW)["method"] == "void"
    assert chain.calls[-1] == ("void", "0.0.11711268")
    late = deal("deal-late", deadline=NOW + timedelta(hours=1))
    s.hold(c, late, NOW)
    chain.now += 2 * 86400  # past delivery deadline + grace = authorizationExpiry
    res = s.refund(c, late, NOW)
    assert res["method"] == "reclaim" and chain.calls[-1] == ("reclaim", "0.0.11711200")
    assert s.status(c, "deal-late") == "REFUNDED"
    assert s.refund(_held_store("deal-late"), late, NOW)["already_on_chain"] is True  # retry after rollback


def test_conflicts_are_reported_not_hidden(setup):
    s, _, c = setup
    with pytest.raises(ValueError, match="Conflicting"):
        s.release(c, deal(), NOW)
    s.hold(c, deal(), NOW)
    s.release(c, deal(), NOW)
    with pytest.raises(SettlementConflict, match="captured"):
        s.refund(_held_store(), deal(), NOW)
    with pytest.raises(SettlementConflict, match="already collected"):
        s.hold(MemoryConn(), deal(), NOW)
    with pytest.raises(NotImplementedError, match="refund collector"):
        s.refund_after_capture(c, deal(), NOW)


def _held_store(deal_id="deal-1"):
    store = MemoryConn()
    store.ops[(deal_id, "hold")] = {"amount": 205000, "result": "{}"}
    return store


def test_rail_router_and_env_selection(setup, monkeypatch):
    s, chain, c = setup
    router = RailSettlement(s, MockLedger())
    assert router.hold(c, deal(), NOW)["adapter"] == "HederaEscrow"
    assert router.hold(c, deal("deal-r", rail="razorpay"), NOW)["adapter"] == "MockLedger"
    assert router.status(c, "deal-r") == "HELD" and len(chain.calls) == 2
    assert settlement_from_env({}).__class__ is MockLedger
    assert settlement_from_env({"SCOUT_SETTLEMENT": "hedera", "PYTEST_CURRENT_TEST": "x"}).__class__ is MockLedger
    with pytest.raises(ValueError, match="Unknown"):
        settlement_from_env({"SCOUT_SETTLEMENT": "paypal"})


def test_hcs_audit_message_carries_real_mode_usdc_and_escrow_hashes(setup):
    import json
    from marketplace.onchain.hcs import build_message
    s, _, c = setup
    s.hold(c, deal(), NOW); s.release(c, deal(), NOW)
    for e, txs in zip(c.events, (["preapprove_tx", "authorize_tx"], ["capture_tx"])):
        row = {"event_id": "e-" + e["kind"], "aggregate_id": "deal-1", "kind": e["kind"],
               "payload": e["payload"], "created_at": NOW.isoformat()}
        pub = json.loads(build_message(row))["pub"]
        assert pub["test_mode"] is False and pub["network"] == "hedera-testnet" and pub["usdc_units"] == 241176
        assert all(pub[k].startswith("0x") and len(pub[k]) == 66 for k in txs), pub

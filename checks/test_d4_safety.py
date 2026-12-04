"""Day 4 safety cases (marketplace/onchain/safety_cases.py) through the real deal service against an
escrow double that models balances, the HTS allowance and expiries. Isolated Supabase schema; no chain."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from eth_utils import keccak

from marketplace.db import isolated_database
from marketplace.onboarding import OnboardingService, seed_demo_user
from marketplace.onchain import reputation as rep
from marketplace.onchain.escrow_client import EscrowRevert
from marketplace.onchain.safety_cases import SafetyCases
from marketplace.onchain.settlement_hedera import HederaEscrowSettlement, UsdcConversion
from marketplace.seed import seed
from marketplace.sellers.seed import seed_cake_shops
from marketplace.sellers.verification import fake_verifier
from test_d2_settlement import account
from test_d4_reputation import BUYER, FakeRegistry

START = datetime(2026, 12, 4, 6, 30, tzinfo=timezone.utc)
OPERATOR, PAYER = account(1, "0.0.11711268"), account(2, "0.0.11711200")
SHOP = "0x" + "cc" * 20
STORE = "0x" + "5e" * 20
UNITS = 241176


class ChainDouble:
    """AuthCaptureEscrow + PreApprovalPaymentCollector + HTS USDC, with reverts like the real ones."""

    def __init__(self, clock):
        self.clock, self.state, self.pre, self.calls = clock, {}, set(), []
        self.balances = {PAYER.evm_address: 17_280_000, SHOP: 1_000_000, STORE: 0}
        self.allowance = 1_550_000
        self.escrow = type("E", (), {"address": "0x93601C8f9dfDF7398daA902a839Fcf4386B6cf77"})()

    # reads
    def chain_timestamp(self): return int(self.clock[0].timestamp())
    def payment_hash(self, info): return keccak(repr(info.as_tuple()).encode())
    def is_pre_approved(self, info): return self.payment_hash(info) in self.pre
    def token_balance(self, token, who): return self.balances.get(who, 0)
    def token_store(self, operator): return STORE

    def payment_state(self, info):
        return dict(self.state.get(self.payment_hash(info),
                                   {"hasCollectedPayment": False, "capturableAmount": 0, "refundableAmount": 0}))

    # writes
    def _send(self, name, ok, reason, simulate, mutate):
        self.calls.append((name, "ok" if ok else ("mined-revert" if not simulate else "simulated-revert")))
        tx = "0x%064x" % len(self.calls)
        if not ok:
            raise EscrowRevert(name, reason if simulate else f"reverted on-chain (tx {tx})", None if simulate else tx)
        mutate()
        return {"function": name, "txHash": tx, "status": 1}

    def _move(self, src, dst, amount):
        self.balances[src] -= amount
        self.balances[dst] = self.balances.get(dst, 0) + amount

    def pre_approve(self, payer, info, simulate=True, gas=None):
        return self._send("preApprove", True, "", simulate, lambda: self.pre.add(self.payment_hash(info)))

    def authorize(self, operator, info, amount, simulate=True, gas=None):
        h = self.payment_hash(info)
        ok = h in self.pre and h not in self.state and self.allowance >= amount
        reason = "PaymentAlreadyCollected" if h in self.state else "SPENDER_DOES_NOT_HAVE_ALLOWANCE"

        def run():
            self.allowance -= amount
            self._move(PAYER.evm_address, STORE, amount)
            self.state[h] = {"hasCollectedPayment": True, "capturableAmount": amount, "refundableAmount": 0}
        return self._send("authorize", ok, reason, simulate, run)

    def capture(self, operator, info, amount, simulate=True, gas=None):
        s = self.state.get(self.payment_hash(info), {})
        expired = self.chain_timestamp() >= info.authorizationExpiry
        ok = not expired and s.get("capturableAmount", 0) >= amount

        def run():
            s.update(capturableAmount=s["capturableAmount"] - amount, refundableAmount=s["refundableAmount"] + amount)
            self._move(STORE, info.receiver, amount)
        return self._send("capture", ok, "AfterAuthorizationExpiry" if expired else "InsufficientAuthorization",
                          simulate, run)

    def void(self, operator, info, simulate=True, gas=None):
        s = self.state.get(self.payment_hash(info), {})

        def run():
            self._move(STORE, PAYER.evm_address, s["capturableAmount"]); s["capturableAmount"] = 0
        return self._send("void", s.get("capturableAmount", 0) > 0, "ZeroAuthorization", simulate, run)

    def reclaim(self, payer, info, simulate=True, gas=None):
        s = self.state.get(self.payment_hash(info), {})
        early = self.chain_timestamp() < info.authorizationExpiry

        def run():
            self._move(STORE, PAYER.evm_address, s["capturableAmount"]); s["capturableAmount"] = 0
        return self._send("reclaim", not early and s.get("capturableAmount", 0) > 0,
                          "BeforeAuthorizationExpiry" if early else "ZeroAuthorization", simulate, run)


class AllowanceDouble:
    def __init__(self, chain):
        self.chain, self.txs = chain, []

    def read(self): return self.chain.allowance
    def wait_for(self, units): return self.chain.allowance

    def set(self, units):
        self.chain.allowance = units
        self.txs.append(units)
        return {"function": "approveTokenAllowance", "amount_units": units, "transaction_id": f"0.0.11711200@{len(self.txs)}.0"}


@pytest.fixture
def run():
    with isolated_database() as db:
        seed(db); seed_cake_shops(db)
        clock = [START]
        seed_demo_user(OnboardingService(db, clock=lambda: clock[0]))
        chain = ChainDouble(clock)
        settlement = HederaEscrowSettlement(chain, OPERATOR, PAYER, SHOP, UsdcConversion(Decimal("85"), Decimal("0.01")))
        registry = FakeRegistry()

        def sleep(seconds):
            clock[0] += timedelta(seconds=seconds)

        cases = SafetyCases(
            db, settlement, allowance=AllowanceDouble(chain), verifier=fake_verifier({206}),
            give_feedback=lambda deal, score, **kw: rep.give_feedback(deal, score, client=registry, signer=BUYER, **kw),
            reputation_summary=lambda agent_id: rep.reputation_summary(agent_id, client=registry),
            now=lambda: clock[0], sleep=sleep, log=lambda *_: None)
        yield cases, chain, registry, clock


def test_allowance_topup_moves_no_money(run):
    cases, chain, _, _ = run
    before = cases.balances()
    ev = cases.allowance_topup(4_000_000)
    assert ev["ok"] and ev["allowance_before_units"] == 1_550_000 and ev["allowance_after_units"] == 4_000_000
    assert cases.balances() == before


def test_dispute_keeps_money_held_until_void(run):
    cases, chain, _, _ = run
    ev = cases.dispute()
    assert ev["ok"], ev["checks"]
    assert ev["usdc_units"] == UNITS and ev["onchain_state_while_disputed"]["capturableAmount"] == UNITS
    assert ev["balances"]["disputed"]["store"] == UNITS and ev["balances"]["after"] == ev["balances"]["before"]
    assert [n for n, _ in chain.calls] == ["preApprove", "authorize", "void"]
    assert all(t["hashscan"].startswith("https://hashscan.io/testnet/transaction/0x") for t in ev["txs"])


def test_timeout_capture_after_expiry_fails_and_payer_reclaims(run):
    cases, chain, _, clock = run
    started = clock[0]
    ev = cases.timeout()
    assert ev["ok"], ev["checks"]
    assert ev["authorization_expiry"] - int(started.timestamp()) <= cases.timeout_window_s + 60  # short expiry
    assert ("capture", "mined-revert") in chain.calls and chain.calls[-1] == ("reclaim", "ok")
    assert ev["late_capture_mined_revert"]["hashscan"].startswith("https://hashscan.io/testnet/transaction/")
    assert cases.s.auth_grace_s == 86400  # default restored


def test_revoked_allowance_blocks_authorize_then_regrants(run):
    cases, chain, _, _ = run
    ev = cases.revoked_allowance(4_000_000)
    assert ev["ok"], ev["checks"]
    assert ev["service_hold_error"] == "SPENDER_DOES_NOT_HAVE_ALLOWANCE"
    assert ("authorize", "simulated-revert") in chain.calls and ("authorize", "mined-revert") in chain.calls
    assert chain.allowance == 4_000_000 and cases.open_holds == []


def test_release_then_feedback_once(run):
    cases, chain, registry, _ = run
    ev = cases.release_and_feedback(95)
    assert ev["ok"], ev["checks"]
    assert ev["balances"]["after"]["shop"] - ev["balances"]["before"]["shop"] == UNITS
    assert ev["feedback"]["status"] == "given" and ev["feedback_retry"]["status"] == "already_given"
    assert ev["reputation_after"]["count"] == 1 and len(registry.calls) == 1
    assert registry.calls[0]["tag2"] == rep.deal_ref(ev["deal_id"])


def test_cleanup_voids_anything_left_held(run):
    cases, chain, _, _ = run
    market, offset = cases._market()
    deal_id = cases._agreed(market, offset)
    cases._hold(market, deal_id)
    assert chain.balances[STORE] == UNITS
    assert len(cases.cleanup()) == 1 and chain.balances[STORE] == 0
    assert cases.cleanup() == []


def test_safety_script_links_sdk_transaction_ids():
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "scripts" / "demo" / "safety_e2e.py"
    spec = importlib.util.spec_from_file_location("safety_e2e", path)
    mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
    assert mod.tx_link("0.0.11711200@1796293167.321756839") == \
        "https://hashscan.io/testnet/transaction/0.0.11711200-1796293167-321756839"
    assert mod.tx_link(None) is None

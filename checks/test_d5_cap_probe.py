"""Day 5 live-demo wiring, offline: the over-cap probe before an escrow hold, and its timeline entries."""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest

from checks.test_d2_settlement import NOW, SHOP, FakeEscrow, MemoryConn, account, deal
from marketplace.onchain.escrow_client import EscrowRevert
from marketplace.onchain.settlement_hedera import (
    CAP_REFUSED_KIND, HederaEscrowSettlement, SettlementConflict, UsdcConversion,
)
from marketplace.tasks import _KIND_ORDER, _describe


class CapEscrow(FakeEscrow):
    """Reverts (mined) an authorize above PaymentInfo.maxAmount, like AuthCaptureEscrow._validatePayment."""

    def __init__(self, accept_over=False):
        super().__init__()
        self.accept_over, self.mined = accept_over, []

    def authorize(self, operator, info, amount, simulate=True, gas=None):
        if amount > info.maxAmount and not self.accept_over:
            assert simulate is False and gas  # the probe must be mined, not only simulated
            tx = "0x%064x" % (1000 + len(self.mined))
            self.mined.append((amount, tx))
            raise EscrowRevert("authorize", f"reverted on-chain (tx {tx})", tx)
        return super().authorize(operator, info, min(amount, info.maxAmount))


def settlement(chain, probe=True):
    return HederaEscrowSettlement(chain, account(1, "0.0.11711268"), account(2, "0.0.11711200"), SHOP,
                                  UsdcConversion(Decimal("85"), Decimal("0.01")), cap_probe=probe)


def test_hold_mines_an_over_cap_authorize_first_and_records_the_refusal():
    chain, c = CapEscrow(), MemoryConn()
    held = settlement(chain).hold(c, deal(), NOW)
    units = held["usdc_units"]
    assert chain.mined == [(units + units // 10, "0x%064x" % 1000)]
    assert held["onchain_state"]["capturableAmount"] == units  # real hold intact
    assert [t["function"] for t in held["txs"]] == ["preApprove", "authorize"]  # probe is not a settlement tx
    assert held["authorize_tx"] != held["cap_probe"]["revert_tx"]
    assert [e["kind"] for e in c.events] == [CAP_REFUSED_KIND, "settlement.hold"]
    probe = c.events[0]["payload"]
    assert probe["attempted_usdc_units"] > probe["max_usdc_units"] == units
    assert probe["hashscan"].endswith(probe["revert_tx"])
    assert _KIND_ORDER[CAP_REFUSED_KIND] <= _KIND_ORDER["settlement.hold"]


def test_probe_is_off_by_default_and_a_retry_never_probes_again():
    chain, c = CapEscrow(), MemoryConn()
    settlement(chain, probe=False).hold(c, deal(), NOW)
    assert chain.mined == [] and [e["kind"] for e in c.events] == ["settlement.hold"]
    chain2, c2 = CapEscrow(), MemoryConn()
    s = settlement(chain2)
    s.hold(c2, deal(), NOW); s.hold(c2, deal(), NOW)
    assert len(chain2.mined) == 1


def test_escrow_accepting_an_over_cap_charge_stops_the_hold():
    with pytest.raises(SettlementConflict):
        settlement(CapEscrow(accept_over=True)).hold(MemoryConn(), deal(), NOW)


def test_timeline_describes_cap_refusal_and_seller_rating():
    ctx = {'deals': {}, 'listings': {}}
    row = {'kind': CAP_REFUSED_KIND, 'payload': {'attempted_usdc_units': 284705, 'max_usdc_units': 258823,
                                                 'hashscan': 'https://hashscan.io/testnet/transaction/0xab'},
           'aggregate_id': 'deal-1'}
    title, detail, tone, category, links = _describe(row, ctx)
    assert title == 'Over-cap charge refused on chain' and tone == 'refused' and 'ExceedsMaxAmount' in detail
    assert links == [{'label': 'HashScan', 'url': 'https://hashscan.io/testnet/transaction/0xab'}]
    rated = _describe({'kind': 'reputation.feedback', 'aggregate_id': 'deal-1',
                       'payload': {'score': 95, 'tx': {'hashscan': 'https://hashscan.io/testnet/transaction/0xcd'}}}, ctx)
    assert rated[0] == 'Seller rated 95/100' and rated[4][0]['url'].endswith('0xcd')

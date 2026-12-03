"""One-approval party checkout (Day 3): the cake deal and the Zepto cart under a single approval.

  plan (party_planner) -> cake deal negotiated (service) + Zepto cart filled (zepto_party)
  -> request(): one approval request with two components, each bound to a content hash
  -> execute(): checks both approvals first, then escrow hold (consumes cake_deal) and the
     Zepto test-mode dry-run receipt (consumes zepto_cart).

Nothing here places a Zepto order: real mode stays refused by zepto_order_gate.
"""
from __future__ import annotations

from marketplace.service import deal_content_hash
from marketplace.zepto_approval import SCOPE as ZEPTO_SCOPE
from marketplace.zepto_cart import cart_hash
from marketplace.zepto_order_gate import execute as zepto_execute

CAKE_SCOPE = 'cake_deal'


def zepto_lines(plan) -> list[dict]:
    """Planner quick-commerce lines -> Zepto fill lines (one per item, share split evenly)."""
    out = []
    for line in plan.lines:
        if line.source_tier != 'quick_commerce' or not line.items:
            continue
        share = line.budget_share_paise // len(line.items) // 100 * 100
        out += [dict(line_id=f'{line.line_id}-{n}', kind=line.kind, source_tier='quick_commerce',
                     quantity=item.quantity, items=[item.phrase], budget_share_paise=share)
                for n, item in enumerate(line.items)]
    return out


class PartyCheckout:
    def __init__(self, market, approvals, clock):
        self.market, self.approvals, self.clock = market, approvals, clock

    def components(self, deal_id: str, cart: dict) -> list[dict]:
        deal = self.market.deal(deal_id)
        return [
            dict(scope=CAKE_SCOPE, content_hash=deal_content_hash(deal), total_paise=int(deal['amount']),
                 summary={'seller': deal['listing_id'], 'rail': deal['rail']}),
            dict(scope=ZEPTO_SCOPE, content_hash=cart_hash(cart), total_paise=cart['subtotal_paise'],
                 summary={'provider': 'zepto', 'items': len(cart['items'])}),
        ]

    def request(self, party_id: str, deal_id: str, cart: dict, mode: str | None = None) -> dict:
        return self.approvals.request(party_id, mode, self.components(deal_id, cart), self.clock())

    async def execute(self, party_id: str, deal_id: str, zepto_cart, owner: str) -> dict:
        """Both approvals must match before anything moves; a changed cart or deal stops both."""
        now = self.clock()
        live = await zepto_cart.view(owner)
        for comp in self.components(deal_id, live):
            self.approvals.require(party_id=party_id, scope=comp['scope'], content_hash=comp['content_hash'],
                                   total_paise=comp['total_paise'], now=now)
        hold = self.market.hold(deal_id, party_id=party_id)
        receipt = await zepto_execute(party_id, zepto_cart, self.approvals, 'test', owner=owner, now=self.clock())
        return {'cake': hold, 'zepto': receipt}

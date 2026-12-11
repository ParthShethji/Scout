"""One-approval checkout (Day 3, generalised on Day 4): a local deal and the Zepto cart under a single approval.

  plan (party_planner) -> local deal negotiated (service) + Zepto cart filled (zepto_party)
  -> request(): one approval request over every ready component, each bound to a content hash
  -> execute(): checks every approval first, then escrow hold (consumes cake_deal) and the
     Zepto test-mode dry-run receipt (consumes zepto_cart).

Either part may be absent (a task with only a cart, or only a deal). Nothing here places a
Zepto order: real mode stays refused by zepto_order_gate.
"""
from __future__ import annotations

from typing import Optional

from marketplace.service import deal_content_hash
from marketplace.zepto_approval import SCOPE as ZEPTO_SCOPE
from marketplace.zepto_cart import cart_hash
from marketplace.zepto_order_gate import execute as zepto_execute

CAKE_SCOPE = 'cake_deal'
STORE_SCOPE = 'store:'  # + provider name: one component per store cart (task flow v2)


def store_component(provider: str, cart, summary: Optional[dict] = None) -> dict:
    """Approval component for a store adapter's ``Cart`` (marketplace.core.contracts). It binds to the
    adapter's ``content_hash``, which covers only the lines Scout manages: the user's own lines in the same
    store cart neither invalidate the approval nor get charged. The scope names the store, so the approval
    also fixes the payee (that store's sandbox stand-in)."""
    return dict(scope=STORE_SCOPE + provider, content_hash=cart.content_hash, total_paise=int(cart.subtotal_paise),
                summary={'provider': provider, 'items': len(cart.items), **(summary or {})})


def zepto_lines(plan) -> list[dict]:
    """Planner quick-commerce lines -> Zepto fill lines: one per planner line, per-item quantities.

    The whole line keeps its budget share, so ZeptoPartyCart.fill splits it fairly across the
    line's phrases while spending (cheap items leave room for the next phrase).
    """
    return [dict(line_id=line.line_id, kind=line.kind, source_tier='quick_commerce', quantity=line.quantity,
                 items=[dict(phrase=item.phrase, quantity=item.quantity) for item in line.items],
                 budget_share_paise=line.budget_share_paise)
            for line in plan.lines if line.source_tier == 'quick_commerce' and line.items]


class PartyCheckout:
    def __init__(self, market, approvals, clock):
        self.market, self.approvals, self.clock = market, approvals, clock

    def components(self, deal_id: Optional[str], cart: Optional[dict]) -> list[dict]:
        out = []
        if deal_id is not None:
            deal = self.market.deal(deal_id)
            out.append(dict(scope=CAKE_SCOPE, content_hash=deal_content_hash(deal), total_paise=int(deal['amount']),
                            summary={'seller': deal['listing_id'], 'rail': deal['rail']}))
        if cart is not None and not isinstance(cart, dict):  # a contracts.Cart: managed lines only
            out.append(store_component(cart.provider, cart))
        elif cart is not None:
            if cart['subtotal_paise'] is None:
                from commerce.discovery.providers import ProviderError
                raise ProviderError('cart_not_approvable')
            out.append(dict(scope=ZEPTO_SCOPE, content_hash=cart_hash(cart), total_paise=cart['subtotal_paise'],
                            summary={'provider': 'zepto', 'items': len(cart['items'])}))
        return out

    def request(self, party_id: str, deal_id: Optional[str], cart: Optional[dict], mode: str | None = None,
                **kwargs) -> dict:
        return self.approvals.request(party_id, mode, self.components(deal_id, cart), self.clock(), **kwargs)

    async def execute(self, party_id: str, deal_id: Optional[str], zepto_cart, owner: Optional[str]) -> dict:
        """Every approval must match before anything moves; a changed cart or deal stops both."""
        if deal_id is None and zepto_cart is None:
            raise ValueError('Nothing to execute')
        now = self.clock()
        live = await zepto_cart.view(owner) if zepto_cart is not None else None
        for comp in self.components(deal_id, live):
            self.approvals.require(party_id=party_id, scope=comp['scope'], content_hash=comp['content_hash'],
                                   total_paise=comp['total_paise'], now=now)
        hold = self.market.hold(deal_id, party_id=party_id) if deal_id is not None else None
        receipt = None
        if zepto_cart is not None:
            receipt = await zepto_execute(party_id, zepto_cart, self.approvals, 'test', owner=owner, now=self.clock())
        return {'cake': hold, 'zepto': receipt}

"""Deterministic counter-offer policies for the simulated seller (and a matching demo buyer).

``ConcessionPolicy`` owns the shop's private floor. The floor is derived inside
``respond`` from the shop's own opening quote and a server-side ratio; it is never
returned, stored, logged or written into a message. Callers only ever see the
seller's action and price (an acceptance or a counter that is at or above the floor).

Demo (1.5 kg chocolate eggless cake, quote ₹2,400):
  buyer ₹1,800 -> seller ₹2,200 -> buyer ₹2,000 -> seller ₹2,050 (final) -> buyer ₹2,050 -> accepted.
"""
from __future__ import annotations

from dataclasses import dataclass

from marketplace.models import MessageProposal, Offer
from marketplace.sellers.cake_menu import rupees


def _price(message) -> int | None:
    offer = message.get('offer')
    return offer.get('price') if isinstance(offer, dict) else None


@dataclass(frozen=True)
class SellerReply:
    action: str  # 'accept' | 'counter'
    offer: Offer
    text: str


@dataclass(frozen=True)
class ConcessionPolicy:
    # Private seller configuration. Never serialise this object into a response.
    floor_bps: int = 8125            # floor = 81.25 % of the opening quote, rounded up to ₹50
    final_margin_paise: int = 10000  # the seller's last counter sits ₹100 above its floor
    step_paise: int = 20000          # concession per buyer counter
    round_paise: int = 5000

    def __repr__(self) -> str:  # keep the ratio out of accidental log lines
        return 'ConcessionPolicy(<private>)'

    def _ask(self, history: list[dict], current: Offer) -> int:
        # Order-independent on purpose: the seller never raises, so its opening quote is its highest price.
        seller_prices = [p for m in history if m.get('role') == 'seller' and (p := _price(m))]
        return max(seller_prices + [current.price])

    def floor(self, history: list[dict], current: Offer) -> int:
        """The shop's private floor. For code-side clamps only; never send, store or log it."""
        round_to = self.round_paise
        return -(-self._ask(history, current) * self.floor_bps // (10000 * round_to)) * round_to

    def final(self, history: list[dict], current: Offer) -> int:
        """The seller's last counter: its floor plus a margin, never above its ask. Safe to put in a counter."""
        return min(self._ask(history, current), self.floor(history, current) + self.final_margin_paise)

    def respond(self, history: list[dict], current: Offer, bid: Offer) -> SellerReply:
        """Answer one buyer counter. ``history`` is the thread before this counter."""
        ask = self._ask(history, current)
        floor = self.floor(history, current)
        final = self.final(history, current)
        counters = sum(1 for m in history if m.get('role') == 'buyer' and _price(m)) + 1
        target = min(current.price, max(final, ask - counters * self.step_paise))
        if bid.price >= target:
            return SellerReply('accept', current.model_copy(update={'price': bid.price}),
                               f'Deal at {rupees(bid.price)}. We will bake it as quoted.')
        text = (f'{rupees(target)} is our final price for this cake.' if target <= final
                else f'We can do {rupees(target)} for this cake.')
        return SellerReply('counter', current.model_copy(update={'price': target}), text)


@dataclass(frozen=True)
class ListingFloorPolicy(ConcessionPolicy):
    """A business seller's policy: the floor is the listing's stored private floor (code only, never a prompt)."""
    floor_paise: int = 1

    def __repr__(self) -> str:
        return 'ListingFloorPolicy(<private>)'

    def floor(self, history: list[dict], current: Offer) -> int:
        return max(1, min(self.floor_paise, self._ask(history, current)))


class AnchoredBuyerNegotiator:
    """Deterministic buyer counters (Negotiator protocol). Sees only the thread and current offer.

    Opens at 75 % of the seller's price, then splits the difference, and matches the
    seller once the gap is ₹100 or less. Prices are rounded down to ₹50.
    """

    def __init__(self, opening_bps: int = 7500, match_within_paise: int = 10000, round_paise: int = 5000):
        self.opening_bps, self.match_within, self.round = opening_bps, match_within_paise, round_paise

    def propose(self, history, offer: Offer) -> MessageProposal:
        bids = [p for m in history if m.get('role') == 'buyer' and (p := _price(m))]
        ask = offer.price
        if not bids:
            price = ask * self.opening_bps // 10000 // self.round * self.round
            text = f'Could you do {rupees(price)} for the same cake and delivery slot?'
        elif ask - (last := max(bids)) <= self.match_within:  # the buyer never lowers, so max = latest bid
            price, text = ask, f'Agreed at {rupees(ask)}.'
        else:
            price = max(last, (last + (ask - last) // 2) // self.round * self.round)
            text = f'Meet me at {rupees(price)}?'
        return MessageProposal(text=text, offer=offer.model_copy(update={'price': max(1, price)}))

"""Simulated seller registry and the hooks the marketplace service calls.

Marketplace ``agents.agent_id`` equals ``seller_id`` for these sellers ("crumbs",
"sugar-rush"). ``quote_provider`` is the entry point for the x402 quote route.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Optional

from marketplace.db import loads
from marketplace.models import Offer
from marketplace.onboarding import constraint_violations, hard_constraints
from marketplace.sellers.cake_menu import CRUMBS_MENU, SUGAR_RUSH_MENU, CakeShop
from marketplace.sellers.negotiation import ConcessionPolicy, SellerReply
from marketplace.sellers.verification import Verification, Verifier, default_verifier, recorded_agents

TRUE = ('true', 'yes', '1')
_NOT_EGGLESS = re.compile(r'\b(?:not|non)[- ]?eggless\b|\bwith eggs?\b|\bcontains eggs?\b', re.I)
_EGGLESS = re.compile(r'\beggless\b', re.I)


@dataclass(frozen=True)
class SellerRecord:
    seller_id: str
    name: str
    template: str
    shop: CakeShop
    agent_id: Optional[int] = None          # ERC-8004 agent ID actually registered
    claimed_agent_id: Optional[int] = None  # what an unregistered seller claims
    payout_address: Optional[str] = None
    policy: ConcessionPolicy = field(default_factory=ConcessionPolicy, repr=False)


def _payout(seller_id: str) -> Optional[str]:
    return (recorded_agents().get(seller_id) or {}).get('payout_address')


SELLERS: dict[str, SellerRecord] = {
    'crumbs': SellerRecord('crumbs', 'Crumbs & Co.', 'agents/crumbs-and-co.json',
                           CakeShop('crumbs', 'Crumbs & Co.', CRUMBS_MENU), agent_id=206,
                           payout_address=_payout('crumbs')),
    'sugar-rush': SellerRecord('sugar-rush', 'Sugar Rush Bakery', 'agents/sugar-rush-bakery.json',
                               CakeShop('sugar-rush', 'Sugar Rush Bakery', SUGAR_RUSH_MENU),
                               claimed_agent_id=999999999,
                               payout_address='0x000000000000000000000000000000000000dEaD'),
}


def quote_provider(seller_id: str, request: dict, *, now: Optional[datetime] = None,
                   verifier: Optional[Verifier] = None) -> dict:
    """Verify the seller's ERC-8004 identity, then quote ``request`` from its menu.

    Returns ``{'status': 'quoted', 'price_paise', 'currency', 'breakdown', 'item', 'delivery',
    'valid_until', 'verification', ...}`` or ``{'status': 'rejected', 'reasons': [...]}``.
    Never includes the seller's private floor.
    """
    record = SELLERS.get(seller_id)
    if record is None:
        return {'status': 'rejected', 'seller_id': seller_id, 'reasons': ['unknown seller']}
    check = (verifier or default_verifier())(record)
    if not check.verified:
        return {'status': 'rejected', 'seller_id': seller_id, 'shop': record.name,
                'reasons': ['seller failed ERC-8004 verification: ' + r for r in check.reasons] or
                           ['seller failed ERC-8004 verification'],
                'verification': check.public()}
    result = record.shop.quote(request, now or datetime.now(timezone.utc))
    result['verification'] = check.public()
    return result


def paid_quote_provider(seller_id: str, request: dict, *, now: Optional[datetime] = None,
                        verifier: Optional[Verifier] = None) -> dict:
    """``quote_provider`` for the x402 route: a refused quote raises ``ValueError`` (HTTP 422),
    so the buyer is only charged the quote fee when a quote is actually issued."""
    result = quote_provider(seller_id, request, now=now, verifier=verifier)
    if result.get('status') != 'quoted':
        raise ValueError('; '.join(result.get('reasons') or ['quote refused']))
    return result


def cake_request_from_need(need: dict, listing_attributes: dict, profile: Optional[dict] = None) -> tuple[dict, list[str]]:
    """Map a marketplace need (string attributes) onto a menu request for one listing."""
    attrs = {k.lower(): v for k, v in {**need.get('attributes', {}), **need.get('hard_attributes', {})}.items()}
    flavour = listing_attributes.get('flavour', '')
    reasons = []
    if attrs.get('flavour') and attrs['flavour'].casefold() != flavour.casefold():
        reasons.append(f'listing is for {flavour}, not {attrs["flavour"]}')
    eggless = str(attrs.get('eggless', '')).lower() in TRUE or 'eggless' in hard_constraints(profile or {})['dietary']
    request = {'flavour': flavour, 'eggless': eggless, 'message': attrs.get('message', ''),
               'delivery_date': attrs.get('delivery_date'), 'delivery_window': attrs.get('delivery_window'),
               'city': need.get('city', 'Bengaluru')}
    for key in ('guests', 'weight_kg'):
        if attrs.get(key):
            request[key] = attrs[key]
    return request, reasons


def quote_problems(quote: dict, request: dict) -> list[str]:
    """Reasons a seller's quote does not match the request it answers (hard rules, amount integrity)."""
    item, problems = quote.get('item') or {}, []
    if request.get('eggless') and item.get('eggless') is not True:
        problems.append('quote is not eggless')
    if request.get('flavour') and str(item.get('flavour', '')).casefold() != str(request['flavour']).casefold():
        problems.append('quote is for a different flavour')
    lines = quote.get('breakdown') or []
    price = quote.get('price_paise')
    if not isinstance(price, int) or isinstance(price, bool) or price <= 0:
        problems.append('quote has no valid amount')
    elif not lines or sum(int(line.get('paise', 0)) for line in lines) != price:
        problems.append('quote amount does not match its itemised breakdown')
    return problems


def offer_violations(profile: dict, listing: dict, offer_terms: str = '') -> list[str]:
    """Hard dietary rules re-checked against the listing *and* the agreed terms (accept / hold time).

    ``listing`` is a listings row (attributes may still be JSON text). Only food listings are checked.
    """
    if not str(listing.get('category', '')).startswith('food.'):
        return []
    attributes = loads(listing['attributes']) if isinstance(listing.get('attributes'), str) else listing.get('attributes') or {}
    found = constraint_violations(profile, attributes, listing.get('title', ''))
    if 'eggless' in hard_constraints(profile)['dietary'] and offer_terms and 'not eggless' not in found:
        if _NOT_EGGLESS.search(offer_terms) or not _EGGLESS.search(offer_terms):
            found.append('offer is not eggless')
    return found


class SellerDesk:
    """What ``Marketplace`` calls: screening, quoting and the seller side of negotiation."""

    def __init__(self, verifier: Optional[Verifier] = None, quote_fetcher=None):
        """``quote_fetcher(seller_id, request) -> {'quote': ..., 'payment': {...}}`` buys each quote from
        the seller's agent (x402); without it the menu is asked directly."""
        self._verifier = verifier
        self._quote_fetcher = quote_fetcher
        self.payments: dict[str, dict] = {}  # listing_id -> x402 payment for the last fetched quote

    def record(self, agent_id: str) -> Optional[SellerRecord]:
        return SELLERS.get(agent_id)

    def verify(self, record: SellerRecord) -> Verification:
        return (self._verifier or default_verifier())(record)

    def screen(self, rows: list[dict], profile: dict) -> tuple[list[dict], list[dict]]:
        """Hard rules before ranking/RFQ: dietary constraints and seller identity. Returns (kept, rejected)."""
        kept, rejected, checks = [], [], {}
        for row in rows:
            reasons = []
            if str(row.get('category', '')).startswith('food.'):
                reasons += constraint_violations(profile, row.get('attributes') or {}, row.get('title', ''))
            record = self.record(row.get('agent_id', ''))
            if record is not None:
                check = checks.get(record.seller_id) or checks.setdefault(record.seller_id, self.verify(record))
                row['identity'] = check.public()
                if not check.verified:
                    reasons += ['seller failed ERC-8004 verification: ' + r for r in check.reasons]
            if reasons:
                rejected.append({'listing_id': row['listing_id'], 'agent_id': row.get('agent_id'),
                                 'title': row.get('title'), 'reasons': reasons, 'identity': row.get('identity')})
            else:
                kept.append(row)
        return kept, rejected

    def offer_for(self, record: SellerRecord, need: dict, profile: dict, listing: dict, rail: str,
                  valid_until: datetime, now: datetime) -> tuple[Optional[Offer], list[str]]:
        """Quote a need against one listing. Verification runs again here: no identity, no quote."""
        check = self.verify(record)
        if not check.verified:
            return None, ['seller failed ERC-8004 verification: ' + r for r in check.reasons]
        attributes = loads(listing['attributes'])
        request, reasons = cake_request_from_need(need, attributes, profile)
        if reasons:
            return None, reasons
        if self._quote_fetcher is not None:
            try:
                paid = self._quote_fetcher(record.seller_id, request)
            except Exception as exc:  # no paid quote, no offer
                return None, [f'paid quote failed: {exc}']
            quote = paid['quote']
            self.payments[listing['listing_id']] = paid['payment']
        else:
            quote = record.shop.quote(request, now)
        if quote['status'] != 'quoted':
            return None, quote['reasons']
        problems = quote_problems(quote, request)
        if problems:  # the seller quoted something other than what was asked: refuse, never rank lower
            return None, problems
        item, slot = quote['item'], quote['delivery']
        ends = datetime.fromisoformat(slot['ends_at'])
        days = min(30, math.ceil((ends - now) / timedelta(days=1)) + 1)
        terms = (f'{record.name}: {item["weight_kg"]:g} kg {item["flavour"]} cake'
                 + (', eggless' if item['eggless'] else '')
                 + (f', message "{item["message"]}"' if item['message'] else '')
                 + f'; delivery {slot["date"]} {slot["window"]} IST. Escrow release on delivery confirmation.')
        return Offer(price=quote['price_paise'], rail=rail, terms=terms, delivery_days=max(1, days),
                     valid_until=valid_until), []

    def respond(self, listing: dict, history: list[dict], current: Offer, bid: Offer) -> Optional[SellerReply]:
        """Seller side of one negotiation turn, or None when the listing has no simulated seller."""
        record = self.record(listing['agent_id'])
        return None if record is None else record.policy.respond(history, current, bid)

"""Simulated seller registry and the hooks the marketplace service calls.

Marketplace ``agents.agent_id`` equals ``seller_id`` for these sellers ("crumbs",
"sugar-rush"). ``quote_provider`` quotes a request from a verified seller's menu.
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
from marketplace.sellers.verification import Verification, Verifier, registry_verifier

TRUE = ('true', 'yes', '1')
_NOT_EGGLESS = re.compile(r'\b(?:not|non)[- ]?eggless\b|\bwith eggs?\b|\bcontains eggs?\b', re.I)
_EGGLESS = re.compile(r'\beggless\b', re.I)


@dataclass(frozen=True)
class SellerRecord:
    seller_id: str
    name: str
    shop: CakeShop
    policy: ConcessionPolicy = field(default_factory=ConcessionPolicy, repr=False)


SELLERS: dict[str, SellerRecord] = {
    'crumbs': SellerRecord('crumbs', 'Crumbs & Co.',
                           CakeShop('crumbs', 'Crumbs & Co.', CRUMBS_MENU)),
    'sugar-rush': SellerRecord('sugar-rush', 'Sugar Rush Bakery',
                               CakeShop('sugar-rush', 'Sugar Rush Bakery', SUGAR_RUSH_MENU)),
}


def quote_provider(seller_id: str, request: dict, *, now: Optional[datetime] = None,
                   verifier: Verifier) -> dict:
    """Verify the seller (``verifier(record)``), then quote ``request`` from its menu.

    Returns ``{'status': 'quoted', 'price_paise', 'currency', 'breakdown', 'item', 'delivery',
    'valid_until', 'verification', ...}`` or ``{'status': 'rejected', 'reasons': [...]}``.
    Never includes the seller's private floor.
    """
    record = SELLERS.get(seller_id)
    if record is None:
        return {'status': 'rejected', 'seller_id': seller_id, 'reasons': ['unknown seller']}
    check = verifier(record)
    if not check.verified:
        return {'status': 'rejected', 'seller_id': seller_id, 'shop': record.name,
                'reasons': ['seller failed verification: ' + r for r in check.reasons] or
                           ['seller failed verification'],
                'verification': check.public()}
    result = record.shop.quote(request, now or datetime.now(timezone.utc))
    result['verification'] = check.public()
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

    def __init__(self, verifier: Optional[Verifier] = None):
        """``verifier(record)`` is an injected double; by default sellers are verified against the
        ``agents`` registry table through the caller's open transaction."""
        self._verifier = verifier

    def record(self, agent_id: str) -> Optional[SellerRecord]:
        return SELLERS.get(agent_id)

    def verify(self, record: SellerRecord, c=None) -> Verification:
        if self._verifier is not None:
            return self._verifier(record)
        if c is None:
            raise ValueError('A database transaction is required to verify a seller against the registry')
        return registry_verifier(c, record)

    def screen(self, rows: list[dict], profile: dict, c=None) -> tuple[list[dict], list[dict]]:
        """Hard rules before ranking/RFQ: dietary constraints and seller verification. Returns (kept, rejected)."""
        kept, rejected, checks = [], [], {}
        for row in rows:
            reasons = []
            if str(row.get('category', '')).startswith('food.'):
                reasons += constraint_violations(profile, row.get('attributes') or {}, row.get('title', ''))
            record = self.record(row.get('agent_id', ''))
            if record is not None:
                check = checks.get(record.seller_id) or checks.setdefault(record.seller_id, self.verify(record, c))
                row['identity'] = check.public()
                if not check.verified:
                    reasons += ['seller failed verification: ' + r for r in check.reasons]
            if reasons:
                rejected.append({'listing_id': row['listing_id'], 'agent_id': row.get('agent_id'),
                                 'title': row.get('title'), 'reasons': reasons, 'identity': row.get('identity')})
            else:
                kept.append(row)
        return kept, rejected

    def offer_for(self, record: SellerRecord, need: dict, profile: dict, listing: dict, rail: str,
                  valid_until: datetime, now: datetime, c=None) -> tuple[Optional[Offer], list[str]]:
        """Quote a need against one listing. Verification runs again here: unverified, no quote."""
        check = self.verify(record, c)
        if not check.verified:
            return None, ['seller failed verification: ' + r for r in check.reasons]
        attributes = loads(listing['attributes'])
        request, reasons = cake_request_from_need(need, attributes, profile)
        if reasons:
            return None, reasons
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
                 + f'; delivery {slot["date"]} {slot["window"]} IST. Payment is released on delivery confirmation.')
        return Offer(price=quote['price_paise'], rail=rail, terms=terms, delivery_days=max(1, days),
                     valid_until=valid_until), []

    def respond(self, listing: dict, history: list[dict], current: Offer, bid: Offer) -> Optional[SellerReply]:
        """Seller side of one negotiation turn, or None when the listing has no simulated seller."""
        record = self.record(listing['agent_id'])
        return None if record is None else record.policy.respond(history, current, bid)


def public_registry(c) -> list[dict]:
    """Public seller registry: identity, status and track record. Never a floor, cap or account id."""
    rows = c.all('SELECT a.agent_id, a.name, a.status, a.completed_deals, a.avg_rating, '
                 '(SELECT count(*) FROM listings l WHERE l.agent_id=a.agent_id) AS listings '
                 'FROM agents a ORDER BY a.agent_id')
    return [{'seller_id': r['agent_id'], 'name': r['name'], 'status': r['status'],
             'completed_deals': int(r['completed_deals']), 'avg_rating': float(r['avg_rating']),
             'listings': int(r['listings'])} for r in rows]

"""Evidence-based requirements; heuristics are never reported as probabilities."""
import re
from decimal import Decimal

from .contracts import Candidate, now

STOP = {'a', 'an', 'the', 'for', 'of', 'get', 'buy', 'some', 'please', 'and', 'with', 'me'}


def tokens(text):
    return set(re.findall(r'[a-z0-9]+', text.casefold())) - STOP


def lexical_relevance(request, offer):
    query = tokens(request.text)
    document = tokens(offer.title + ' ' + ' '.join(offer.attributes.values()))
    return len(query & document) / max(1, len(query))


def normalized_pack(size, unit):
    factor, base = {'l': (1000, 'ml'), 'kg': (1000, 'g')}.get(unit, (1, unit))
    return Decimal(size) * factor, base


def evaluate(request, offer, *, clock=now, relevance=None):
    relevance = lexical_relevance(request, offer) if relevance is None else relevance
    checks = {'relevance': 'pass' if relevance >= .25 else 'fail'}

    def check(name, fact, predicate):
        checks[name] = 'unknown' if fact is None else ('pass' if predicate(fact) else 'fail')

    check('quantity', offer.available_quantity, lambda n: n >= request.quantity)
    if request.allow_split_quantity and offer.available_quantity is not None and 0 < offer.available_quantity < request.quantity:
        checks['quantity'] = 'unknown'  # usable only as an explicitly selected partial allocation
    check('serviceability', offer.serviceable, bool)
    check('freshness', offer.expires_at, lambda t: t > clock())
    if request.location:
        check('location', offer.location, lambda s: s.casefold() == request.location.casefold())
    else:
        checks['location'] = 'unknown'
    if request.category:
        check('category', offer.category, lambda s: s == request.category)
    for key, value in request.filters.items():
        if key == 'product_family':
            check(key, offer.attributes.get('product_family') or offer.attributes.get('model'),
                  lambda s: bool(re.search(r'\b' + re.escape(value) + r'(?:\b|\d)', s, re.I)))
        else:
            check(key, offer.attributes.get(key), lambda s: s.casefold() == value.casefold())
    if request.excluded_brands:
        check('excluded_brands', offer.attributes.get('brand'),
              lambda s: s.casefold() not in [b.casefold() for b in request.excluded_brands])
    if request.pack_size is not None:
        actual = (offer.pack_size, offer.pack_unit) if offer.pack_size is not None and offer.pack_unit else None
        check('pack_size', actual, lambda p: normalized_pack(*p) == normalized_pack(request.pack_size, request.pack_unit))
    if request.delivery_deadline:
        check('delivery_deadline', offer.delivery_by, lambda t: t <= request.delivery_deadline)
    if request.budget_paise is not None:
        total = None if offer.unit_price_paise is None or offer.group_fee_paise is None else (
            offer.unit_price_paise * request.quantity + offer.group_fee_paise)
        check('affordability', total, lambda p: p <= request.budget_paise)
    for requirement in request.unresolved:
        checks['unresolved:' + requirement] = 'unknown'
    missing = [p for p in request.preferences if not tokens(p) <= tokens(offer.title + ' ' + ' '.join(offer.attributes.values()))]
    state = 'rejected' if 'fail' in checks.values() else 'provisional' if 'unknown' in checks.values() else 'qualified'
    return Candidate(offer=offer, eligibility=state, checks=checks, relevance=relevance, missing_features=missing)

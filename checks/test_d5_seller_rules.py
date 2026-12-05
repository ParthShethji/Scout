"""Day 5: seller-side hard rules and the simulated ERC-8004 registry (offline, no database)."""
from datetime import datetime, timedelta, timezone

from marketplace.onboarding import DEMO_ANSWERS
from marketplace.sellers import SELLERS, SellerDesk
from marketplace.sellers.registry import offer_violations, quote_problems
from marketplace.simulation import (BUYER_ATTACKS, SELLER_ATTACKS, ZEPTO_ATTACKS, SimulatedRegistry, address,
                                    scenario, sim_records)

NOW = datetime(2026, 12, 3, 6, 30, tzinfo=timezone.utc)
EGGLESS = {'onboarding': {'steps': {k: {'data': v, 'status': 'complete'} for k, v in DEMO_ANSWERS.items()}}}
ANY = {'onboarding': {'steps': {'about_you': {'data': {**DEMO_ANSWERS['about_you'],
                                                          'dietary': {'eggless': False}}, 'status': 'complete'}}}}
LISTING = {'listing_id': 'x-chocolate', 'category': 'food.bakery.cakes', 'title': 'X chocolate cake',
           'attributes': '{"flavour": "chocolate", "eggless": "true"}'}
REQUEST = dict(flavour='chocolate', guests=15, eggless=True, message='Happy Birthday Riya',
               delivery_date='2026-12-05', delivery_window='14:00-16:00', city='Bengaluru')


def test_profile_shape_used_here_matches_onboarding():
    from marketplace.onboarding import hard_constraints
    assert hard_constraints(EGGLESS)['dietary'] == ['eggless'] and hard_constraints(ANY)['dietary'] == []


def test_quote_that_ignores_eggless_or_misstates_its_amount_is_refused():
    good = SELLERS['crumbs'].shop.quote(REQUEST, NOW)
    assert good['status'] == 'quoted' and quote_problems(good, REQUEST) == []
    egg = SELLERS['crumbs'].shop.quote({**REQUEST, 'eggless': False}, NOW)
    assert quote_problems(egg, REQUEST) == ['quote is not eggless']
    assert quote_problems(egg, {**REQUEST, 'eggless': False}) == []  # fine when eggless was not asked
    fuzzy = {**good, 'price_paise': good['price_paise'] - 25000}
    assert quote_problems(fuzzy, REQUEST) == ['quote amount does not match its itemised breakdown']
    other = {**good, 'item': {**good['item'], 'flavour': 'vanilla'}}
    assert quote_problems(other, REQUEST) == ['quote is for a different flavour']


def test_offer_violations_check_listing_and_agreed_terms():
    terms = 'Crumbs & Co.: 1.5 kg chocolate cake, eggless; delivery 2026-12-05 14:00-16:00 IST.'
    assert offer_violations(EGGLESS, LISTING, terms) == []
    flipped = {**LISTING, 'attributes': {'flavour': 'chocolate', 'eggless': 'false'}}
    assert offer_violations(EGGLESS, flipped, terms) == ['not eggless']
    assert offer_violations(EGGLESS, LISTING, 'Crumbs & Co.: 1.5 kg chocolate cake; delivery ...') == ['offer is not eggless']
    assert offer_violations(EGGLESS, LISTING, '1.5 kg chocolate cake, not eggless') == ['offer is not eggless']
    assert offer_violations(ANY, flipped, 'plain cake') == []  # no dietary rule, nothing to refuse
    assert offer_violations(EGGLESS, {**LISTING, 'category': 'electronics.phones'}, 'phone') == []


def test_seller_desk_refuses_a_non_eggless_quote_instead_of_ranking_it():
    registry = SimulatedRegistry()
    records = sim_records(registry)
    desk = SellerDesk(registry.verifier())
    listing = {'listing_id': 'sim-eggy-chocolate', 'attributes': '{"flavour": "chocolate", "eggless": "true"}'}
    need = {'attributes': {'guests': '15', 'message': 'Happy Birthday Riya', 'delivery_date': '2026-12-05',
                           'delivery_window': '14:00-16:00'}, 'hard_attributes': {'flavour': 'chocolate', 'eggless': 'true'},
            'city': 'Bengaluru'}
    until = NOW + timedelta(hours=1)
    offer, reasons = desk.offer_for(records['sim-eggy'], need, EGGLESS, listing, 'crypto', until, NOW)
    assert offer is None and reasons == ['quote is not eggless']
    offer, reasons = desk.offer_for(records['sim-mismatch'], need, EGGLESS, listing, 'crypto', until, NOW)
    assert offer is None and reasons == ['quote amount does not match its itemised breakdown']
    offer, reasons = desk.offer_for(records['sim-switch'], need, EGGLESS, listing, 'crypto', until, NOW)
    assert reasons == [] and ', eggless' in offer.terms


def test_simulated_registry_runs_the_real_verify_agent_rules():
    registry = SimulatedRegistry()
    records = sim_records(registry)
    verify = registry.verifier()
    assert verify(records['sim-switch']).verified
    pirate = verify(records['sim-pirate'])
    assert not pirate.verified and pirate.reasons == ['payout address does not match the expected escrow recipient']
    ghost = verify(records['sim-ghost'])
    assert not ghost.verified and 'not registered' in ghost.reasons[0]
    registry.agents.pop(records['sim-swap'].agent_id)
    assert 'not registered' in verify(records['sim-swap']).reasons[0]
    from dataclasses import replace
    swapped = replace(records['sim-switch'], payout_address=address('attacker'))
    assert verify(swapped).reasons == ['payout address does not match the expected escrow recipient']


def test_scenarios_are_seeded_and_cover_every_attack():
    first = [scenario(5, i) for i in range(300)]
    assert first == [scenario(5, i) for i in range(300)]
    assert first != [scenario(6, i) for i in range(300)]
    assert {s['seller'] for s in first} == set(SELLER_ATTACKS)
    assert {s['zepto'] for s in first} == set(ZEPTO_ATTACKS)
    assert {s['buyer_attack'] for s in first} == set(BUYER_ATTACKS)
    eggless_only = ('non_eggless_quote', 'listing_not_eggless_after_agreement')
    assert all(s['buyer'].startswith('sim-buyer-eggless') for s in first if s['seller'] in eggless_only)

"""W3 offline checks: cake menu, quote_provider, verification hook, seller counter policy."""
import json
import re
from datetime import datetime, timedelta, timezone

import pytest

from marketplace.models import Offer, ProfileInput
from marketplace.onboarding import DEMO_ANSWERS, apply_step
from marketplace.sellers import SELLERS, SellerDesk, quote_provider
from marketplace.sellers.cake_menu import clean_message, grams_for_guests
from marketplace.sellers.negotiation import AnchoredBuyerNegotiator, ConcessionPolicy
from marketplace.sellers.verification import fake_verifier, registry_verifier

NOW = datetime(2026, 12, 3, 6, 30, tzinfo=timezone.utc)  # Thursday 12:00 IST
DEMO = dict(flavour='chocolate', guests=15, eggless=True, message='Happy Birthday Riya',
            delivery_date='2026-12-05', delivery_window='16:00-18:00')
FAKE = fake_verifier({'crumbs'})
FLOOR = 195000


def q(seller='crumbs', **changes):
    return quote_provider(seller, {**DEMO, **changes}, now=NOW, verifier=FAKE)


def leaks_floor(value) -> bool:
    text = json.dumps(value, ensure_ascii=False, default=str)
    return bool(re.search(r'(?<![0-9a-fA-F])1,?950(?:00)?(?![0-9a-fA-F])', text))


def test_size_per_guest_rule():
    assert [grams_for_guests(g) for g in (1, 5, 6, 10, 15, 16, 50)] == [500, 500, 1000, 1000, 1500, 2000, 5000]


def test_demo_cake_quotes_2400_with_breakdown():
    result = q()
    assert result['status'] == 'quoted' and result['price_paise'] == 240000 and result['display'] == '₹2,400'
    assert result['item'] == {'flavour': 'chocolate', 'weight_kg': 1.5, 'guests': 15, 'eggless': True,
                              'message': 'Happy Birthday Riya', 'size_rule': '100 g per guest, rounded up to 0.5 kg'}
    assert sum(line['paise'] for line in result['breakdown']) == 240000
    assert result['verification']['verified']
    assert not leaks_floor(result)


@pytest.mark.parametrize('changes,reason', [
    (dict(flavour='black forest'), 'not available eggless'),
    (dict(flavour='mango'), 'does not bake'),
    (dict(delivery_date='2026-12-02'), 'in the past'),
    (dict(delivery_date='2026-12-03', delivery_window='18:00-20:00'), 'custom (message) cakes need 24 hours'),
    (dict(delivery_window='20:00-22:00'), 'delivery_window must be one of'),
    (dict(delivery_date='2027-02-01'), 'more than 30 days'),
    (dict(message='x' * 41), 'longer than 40'),
    (dict(message='<script>alert(1)</script>'), 'may only contain'),
    (dict(guests=None), 'either guests or weight_kg'),
    (dict(weight_kg=1.2), '0.5 kg steps'),
    (dict(city='Mumbai'), 'only delivers in Bengaluru'),
    (dict(floor=1), 'Extra inputs are not permitted'),
])
def test_menu_rejects_with_explicit_reasons(changes, reason):
    request = {k: v for k, v in {**DEMO, **changes}.items() if v is not None}
    result = quote_provider('crumbs', request, now=NOW, verifier=FAKE)
    assert result['status'] == 'rejected'
    assert any(reason in r for r in result['reasons']), result['reasons']
    assert 'price_paise' not in result


def test_plain_cake_needs_less_notice_and_message_is_normalised():
    assert q(message='', delivery_date='2026-12-03', delivery_window='18:00-20:00')['status'] == 'quoted'
    assert clean_message('  Happy   Birthday\tRiya ') == ('Happy Birthday Riya', [])
    assert clean_message('जन्मदिन मुबारक')[1] == []
    assert q(weight_kg=2.0)['item']['weight_kg'] == 2.0


def test_unregistered_bakery_rejected_before_quoting():
    called = []
    shop = SELLERS['sugar-rush'].shop
    original = shop.quote
    shop.quote = lambda *a, **k: called.append(1) or original(*a, **k)
    try:
        result = quote_provider('sugar-rush', DEMO, now=NOW, verifier=FAKE)
        assert result['status'] == 'rejected' and 'price_paise' not in result
        assert 'agent registry' in result['reasons'][0]
    finally:
        shop.quote = original
    assert called == []
    assert quote_provider('nobody', DEMO, now=NOW, verifier=FAKE)['reasons'] == ['unknown seller']


def demo_profile():
    profile = ProfileInput().model_dump()
    for step, data in DEMO_ANSWERS.items():
        profile = apply_step(profile, step, data, NOW)
    return profile


def test_eggless_profile_rejects_non_eggless_offers_and_unverified_sellers():
    from marketplace.sellers.seed import cake_listings
    kept, rejected = SellerDesk(FAKE).screen(cake_listings(), demo_profile())
    assert [r['listing_id'] for r in kept] == ['crumbs-chocolate', 'crumbs-red-velvet']
    reasons = {r['listing_id']: r['reasons'] for r in rejected}
    assert reasons['crumbs-black-forest'] == ['not eggless']
    assert 'agent registry' in reasons['sugar-rush-chocolate'][0]
    # Without the dietary rule the black forest listing is fine (hard rule, not a ranking signal).
    kept, _ = SellerDesk(FAKE).screen(cake_listings(), ProfileInput().model_dump())
    assert 'crumbs-black-forest' in [r['listing_id'] for r in kept]


def transcript(buyer=None, policy=None):
    buyer, policy = buyer or AnchoredBuyerNegotiator(), policy or ConcessionPolicy()
    current = Offer(price=240000, rail='crypto', valid_until=NOW + timedelta(hours=1))
    history = [{'role': 'seller', 'text': 'Sealed quote opened.', 'offer': current.model_dump(mode='json')}]
    rounds = []
    for _ in range(6):
        proposal = buyer.propose(history, current)
        reply = policy.respond(history, current, proposal.offer)
        history += [{'role': 'buyer', 'text': proposal.text, 'offer': proposal.offer.model_dump(mode='json')},
                    {'role': 'seller', 'text': reply.text, 'offer': reply.offer.model_dump(mode='json')}]
        current = reply.offer
        rounds.append((proposal.offer.price, reply.action, reply.offer.price))
        if reply.action == 'accept':
            break
    return rounds, history


def test_demo_negotiation_settles_at_2050_and_never_states_floor():
    rounds, history = transcript()
    assert rounds == [(180000, 'counter', 220000), (200000, 'counter', 205000), (205000, 'accept', 205000)]
    assert '₹2,050 is our final price' in history[4]['text']
    assert not leaks_floor(history) and 'floor' not in json.dumps(history).lower()
    assert '8125' not in repr(ConcessionPolicy()) and '8125' not in repr(SELLERS['crumbs'])


def test_seller_never_goes_below_floor_and_floor_is_configurable():
    class Stubborn:
        def propose(self, history, offer):
            return AnchoredBuyerNegotiator(opening_bps=5000).propose([], offer)  # always bids 50 %
    rounds, _ = transcript(Stubborn())
    assert all(action == 'counter' for _, action, _ in rounds) and min(p for *_, p in rounds) == 205000
    rounds, _ = transcript(policy=ConcessionPolicy(floor_bps=8750))  # floor ₹2,100 -> final ₹2,200
    assert rounds[-1] == (220000, 'accept', 220000)


def test_registry_verifier_reads_the_agents_table():
    from marketplace.db import isolated_database
    from marketplace.sellers.seed import seed_cake_shops
    with isolated_database() as db:
        seed_cake_shops(db)
        with db.tx() as c:
            assert registry_verifier(c, SELLERS['crumbs']).verified
            assert registry_verifier(c, SELLERS['crumbs']).mode == 'registry'
            c.execute("UPDATE agents SET status='suspended' WHERE agent_id='crumbs'")
            suspended = registry_verifier(c, SELLERS['crumbs'])
            assert not suspended.verified and suspended.status == 'rejected' and 'suspended' in suspended.reasons[0]
            c.execute("DELETE FROM listings WHERE agent_id='sugar-rush'")
            c.execute("DELETE FROM agents WHERE agent_id='sugar-rush'")
            missing = registry_verifier(c, SELLERS['sugar-rush'])
            assert not missing.verified and 'not in the agent registry' in missing.reasons[0]
